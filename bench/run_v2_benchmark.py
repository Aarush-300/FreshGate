"""Three-level reproducible evaluation framework for FreshGate 2.0.

Level 1: Deterministic offline component & rule evaluation (normalization, quotation validation,
         temporal reasoning, deterministic verdict settlement R0-R7, scoring, policy enforcement).
Level 2: Full end-to-end FreshGate 2.0 pipeline over recorded search/extract fixtures
         across 180 dev and 160 held-out stratified claims (340 total).
Level 3: Live end-to-end evaluation against real Tavily Search/Extract + configured LLM APIs
         (when --live is explicitly specified with valid .env credentials).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from core.atomic_claims import enrich_atomic_claim
from core.cache import SQLiteClaimCache
from core.evidence import build_normalized_evidence, validate_quotation
from core.extractor import ClaimExtractor
from core.llm import LLMClient, OpenAILLMClient
from core.models import Claim
from core.persistence import SQLiteFeatureStore
from core.pipeline import FreshGatePipeline
from core.policies import evaluate_policy_result
from core.policy_models import PolicyConfig
from core.schemas_v2 import CanonicalVerdict, utc_now_iso
from core.scoring_v2 import compute_freshness_dimensions_v2
from core.source_authority import assign_independence_groups
from core.temporal import analyze_temporal_state
from core.verdict_engine import settle_verdict_deterministic
from core.verifier import ClaimVerifier, TavilySearchClient

CLASSES: Tuple[str, ...] = (
    "SUPPORTED",
    "STALE",
    "INCORRECT_AT_ORIGIN",
    "CONTRADICTED",
    "CONFLICTING",
    "UNVERIFIABLE",
    "NOT_APPLICABLE",
)


def wilson_ci(successes: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    """Compute exact 95% Wilson binomial confidence interval in [0.0, 1.0]."""
    if total <= 0:
        return (0.0, 0.0)
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4 * total)) / total)) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


class FixtureTavilyClient:
    """Recorded fixture provider supporting search & extract plus failure simulation."""

    supports_multipass = True

    def __init__(self, items: List[Dict[str, Any]]) -> None:
        self.items = items
        self.by_entity = {(it.get("entity") or "").lower(): it for it in items if it.get("entity")}
        self.by_claim = {(it.get("claim_text") or "").lower(): it for it in items}
        self.search_calls = 0
        self.extract_calls = 0

    def _find_item(self, query: str) -> Optional[Dict[str, Any]]:
        ql = (query or "").lower()
        for ent, it in self.by_entity.items():
            if ent and ent in ql:
                return it
        for cl, it in self.by_claim.items():
            if cl and (cl in ql or ql in cl):
                return it
        return None

    async def search(self, query: str, max_results: int = 5, **kwargs: Any) -> List[Dict[str, Any]]:
        self.search_calls += 1
        pass_name = str(kwargs.get("pass_name") or "pass_1_discovery")
        it = self._find_item(query)
        if not it:
            return []
        if it.get("simulate_search_failure"):
            raise TimeoutError("Simulated Tavily HTTP 429 / request timeout")
        out = []
        for s in it.get("recorded_sources", []):
            if s.get("counter_evidence_only") and pass_name != "pass_4_counter_evidence":
                continue
            if s.get("extraction_status") == "failed":
                out.append({"url": s["url"], "content": "", "published_date": s.get("published_date")})
            else:
                out.append({
                    "url": s["url"],
                    "content": s.get("content") or "",
                    "published_date": s.get("published_date"),
                    "updated_at": s.get("updated_at"),
                })
        return out[:max_results]

    async def extract(self, urls: List[str], **_kwargs: Any) -> Dict[str, Any]:
        self.extract_calls += 1
        results = []
        failed = []
        url_set = set(urls)
        for it in self.items:
            if it.get("simulate_search_failure"):
                continue
            for s in it.get("recorded_sources", []):
                if s["url"] in url_set:
                    if s.get("extraction_status") == "failed":
                        failed.append({"url": s["url"], "reason": "simulated_extract_failure"})
                    else:
                        results.append({
                            "url": s["url"],
                            "raw_content": s.get("raw_content") or s.get("content") or "",
                            "published_date": s.get("published_date"),
                        })
        return {"results": results, "failed_results": failed}


class FixtureLLMClient(LLMClient):
    """Deterministic fixture extractor and structured evidence judge."""

    def __init__(self, items: List[Dict[str, Any]]) -> None:
        self.items = items
        self.by_answer = {it["answer_text"].strip(): it for it in items}
        self.by_claim = {it["claim_text"].strip(): it for it in items}

    async def complete(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        if "Analyze and extract all atomic factual claims" in prompt:
            raw_txt = prompt.split("\n\n", 1)[-1].strip()
            it = self.by_answer.get(raw_txt)
            if it:
                return json.dumps([{
                    "id": "c1",
                    "text": it["claim_text"],
                    "type": "pricing" if "pricing" in it["domain"] else (
                        "version" if it["domain"] == "software_versions" else (
                            "leadership" if it["domain"] == "leadership" else it["domain"]
                        )
                    ),
                    "entities": [it["entity"]] if it.get("entity") else [],
                    "entity": it.get("entity"),
                    "attribute": it.get("attribute"),
                    "claimed_value": it.get("claimed_value"),
                    "confidence": 0.95,
                }])
            return "[]"

        for claim_text, it in self.by_claim.items():
            if claim_text in prompt:
                return json.dumps(it.get("recorded_judge") or {"verdict": "unverifiable"})
        return json.dumps({"verdict": "unverifiable"})


def compute_classification_metrics(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute per-class P/R/F1, Macro F1, confusion matrix, FVR, coverage, quotation authenticity, and latencies."""
    n = len(records)
    matrix: Dict[str, Dict[str, int]] = {c: {c2: 0 for c2 in CLASSES} for c in CLASSES}
    correct = 0
    verifiable_total = 0
    covered = 0
    abstained = 0
    false_verifications = 0
    false_stale = 0
    non_stale_total = 0
    quote_checks = 0
    quote_valid = 0
    fabricated_accepted = 0
    temporal_total = 0
    temporal_correct = 0
    latencies: List[float] = []
    api_calls: List[int] = []
    credits: List[float] = []

    for rec in records:
        exp = rec["expected"]
        pred = rec["predicted"]
        if exp in matrix and pred in matrix[exp]:
            matrix[exp][pred] += 1
        if exp == pred:
            correct += 1
        if exp != "NOT_APPLICABLE":
            verifiable_total += 1
            if pred == "UNVERIFIABLE":
                abstained += 1
            else:
                covered += 1
        if pred == "SUPPORTED" and exp in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED", "UNVERIFIABLE", "CONFLICTING"}:
            false_verifications += 1
        if exp != "STALE":
            non_stale_total += 1
            if pred == "STALE":
                false_stale += 1

        for q_info in rec.get("quote_checks", []):
            quote_checks += 1
            if q_info["valid"] or (q_info["expected_fabricated"] and q_info["status"] == "rejected_fabricated"):
                quote_valid += 1
            if q_info["expected_fabricated"] and q_info["valid"]:
                fabricated_accepted += 1

        if rec.get("temporal_expected") is not None:
            temporal_total += 1
            if rec.get("temporal_expected") == rec.get("temporal_pred"):
                temporal_correct += 1
        if rec.get("latency_ms") is not None:
            latencies.append(float(rec["latency_ms"]))
        if rec.get("api_calls") is not None:
            api_calls.append(int(rec["api_calls"]))
        if rec.get("credits") is not None:
            credits.append(float(rec["credits"]))

    per_class: Dict[str, Dict[str, float]] = {}
    f1_scores: List[float] = []
    for cls in CLASSES:
        tp = matrix[cls][cls]
        fp = sum(matrix[other][cls] for other in CLASSES if other != cls)
        fn = sum(matrix[cls][other] for other in CLASSES if other != cls)
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec_val = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec_val / (prec + rec_val)) if (prec + rec_val) else 0.0
        support = tp + fn
        per_class[cls] = {
            "support": support,
            "precision": round(prec, 4),
            "recall": round(rec_val, 4),
            "f1": round(f1, 4),
        }
        if support > 0:
            f1_scores.append(f1)

    macro_f1 = round(sum(f1_scores) / max(1, len(f1_scores)), 4)
    acc = round(correct / max(1, n), 4)
    sorted_lat = sorted(latencies)
    p50 = round(statistics.median(sorted_lat), 2) if sorted_lat else 0.0
    p95 = round(sorted_lat[min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))], 2) if sorted_lat else 0.0

    return {
        "total_items": n,
        "accuracy": acc,
        "accuracy_ci_95": wilson_ci(correct, n),
        "macro_f1": macro_f1,
        "stale_precision": per_class["STALE"]["precision"],
        "stale_recall": per_class["STALE"]["recall"],
        "false_verification_rate": round(false_verifications / max(1, n), 4),
        "false_stale_rate": round(false_stale / max(1, non_stale_total), 4),
        "abstention_rate": round(abstained / max(1, verifiable_total), 4),
        "coverage": round(covered / max(1, verifiable_total), 4),
        "quotation_authenticity_rate": round(quote_valid / max(1, quote_checks), 4) if quote_checks else 1.0,
        "fabricated_quotes_accepted": fabricated_accepted,
        "temporal_accuracy": round(temporal_correct / max(1, temporal_total), 4) if temporal_total else 1.0,
        "median_latency_ms": p50,
        "p95_latency_ms": p95,
        "mean_api_requests_per_claim": round(sum(api_calls) / max(1, len(api_calls)), 2) if api_calls else 0.0,
        "total_estimated_credits": round(sum(credits), 2),
        "per_class": per_class,
        "confusion_matrix": matrix,
    }


def run_level1_deterministic(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Level 1: Deterministic offline evaluation of evidence normalization, quote validation, temporal & settlement."""
    records: List[Dict[str, Any]] = []
    for it in items:
        t0 = time.perf_counter()
        claim = enrich_atomic_claim({
            "id": it["id"],
            "text": it["claim_text"],
            "entity": it.get("entity"),
            "attribute": it.get("attribute"),
            "claimed_value": it.get("claimed_value"),
            "generated_at": it.get("generated_at"),
        }, generated_at=it.get("generated_at"))

        judge_evals = {e["url"]: e for e in (it.get("recorded_judge") or {}).get("evidence_evaluations", []) if e.get("url")}
        norm_evs = []
        quote_checks = []
        for raw_src in it.get("recorded_sources", []):
            url = raw_src["url"]
            je = judge_evals.get(url, {})
            rev_txt = raw_src.get("raw_content") or ""
            rev_rec = {"revision_id": f"rev-{uuid.uuid4().hex[:10]}", "content_text": rev_txt, "published_at": raw_src.get("published_date")} if rev_txt else None
            ne = build_normalized_evidence(
                claim=claim.model_dump(),
                raw_result={"url": url, "content": raw_src.get("content", ""), "raw_content": rev_txt, "published_date": raw_src.get("published_date"), "updated_at": raw_src.get("updated_at")},
                revision_record=rev_rec,
                proposed_quote=je.get("quotation"),
                stance=je.get("stance", "contextual"),
                effective_at=je.get("effective_date"),
                extracted_value=je.get("extracted_value"),
            )
            norm_evs.append(ne.model_dump())
            if it.get("adversarial_tag") == "fabricated_quote" or je.get("quotation"):
                q_valid = ne.quote_validation_status in {"exact_match", "normalized_match", "matched_in_snippet_only"}
                quote_checks.append({
                    "expected_fabricated": it.get("adversarial_tag") == "fabricated_quote",
                    "valid": q_valid,
                    "status": ne.quote_validation_status,
                })

        assign_independence_groups(norm_evs)
        temp = analyze_temporal_state(
            claim=claim.model_dump(),
            evidence_items=norm_evs,
            answer_generated_at=it.get("generated_at"),
        )
        decision = settle_verdict_deterministic(
            claim=claim.model_dump(),
            evidence_items=norm_evs,
            temporal_analysis=temp,
            retrieval_error="simulated_failure" if it.get("simulate_search_failure") else None,
        )
        # Verify scorer & policy invariants run cleanly without crash
        scores = compute_freshness_dimensions_v2(
            canonical_verdict=decision.canonical_verdict,
            volatility_class=claim.volatility_class,
            evidence_items=norm_evs,
        )
        assert 0 <= scores["freshness_score"] <= 100
        records.append({
            "id": it["id"],
            "expected": it["expected_canonical_verdict"],
            "predicted": decision.canonical_verdict,
            "quote_checks": quote_checks,
            "temporal_expected": it.get("expected_original_correctness"),
            "temporal_pred": temp.original_correctness,
            "latency_ms": (time.perf_counter() - t0) * 1000,
        })
    return compute_classification_metrics(records)


async def run_level2_pipeline(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Level 2: Full FreshGatePipeline end-to-end verification using recorded fixture providers."""
    with tempfile.TemporaryDirectory() as tmp:
        tav = FixtureTavilyClient(items)
        llm = FixtureLLMClient(items)
        cache = SQLiteClaimCache(db_path=str(Path(tmp) / "lvl2_cache.db"))
        fstore = SQLiteFeatureStore(db_path=str(Path(tmp) / "lvl2_features.db"))
        pipeline = FreshGatePipeline(
            extractor=ClaimExtractor(llm_client=llm),
            verifier=ClaimVerifier(tavily_client=tav, judge_llm=llm),
            cache=cache,
            history_store=fstore,
        )
        records: List[Dict[str, Any]] = []
        for it in items:
            t0 = time.perf_counter()
            res = await pipeline.verify(
                it["answer_text"],
                generated_at=it.get("generated_at"),
                mode="standard",
                bypass_cache=True,
            )
            lat = (time.perf_counter() - t0) * 1000
            c = res.claims[0] if res.claims else None
            pred = (c.canonical_verdict if c else None) or ("NOT_APPLICABLE" if res.status == "no_claims_detected" else "UNVERIFIABLE")
            q_checks = []
            if c:
                for ev in c.evidence_items or []:
                    if it.get("adversarial_tag") == "fabricated_quote" or ev.get("quotation"):
                        q_checks.append({
                            "expected_fabricated": it.get("adversarial_tag") == "fabricated_quote",
                            "valid": ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"},
                            "status": ev.get("quote_validation_status"),
                        })
            records.append({
                "id": it["id"],
                "expected": it["expected_canonical_verdict"],
                "predicted": pred,
                "quote_checks": q_checks,
                "temporal_expected": it.get("expected_original_correctness"),
                "temporal_pred": (c.temporal_state or {}).get("original_correctness") if c else "unknown",
                "latency_ms": lat,
                "api_calls": res.summary.api_calls,
                "credits": res.summary.estimated_credits,
            })
        return compute_classification_metrics(records)


async def run_level3_live() -> Dict[str, Any]:
    """Level 3: Live end-to-end evaluation against real Tavily Search/Extract + configured LLM."""
    tav_key = os.getenv("TAVILY_API_KEY", "").strip()
    llm_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not tav_key or not llm_key:
        return {"skipped": True, "reason": "Missing TAVILY_API_KEY or OPENAI_API_KEY"}

    live_cases = [
        {"id": "LIVE-01", "answer": "Python 2.7 is the currently supported stable Python release.", "generated_at": "2026-01-01", "expected": "contradicted"},
        {"id": "LIVE-02", "answer": "The speed of light in vacuum is approximately 299,792,458 meters per second.", "generated_at": "2020-01-01", "expected": "confirmed"},
        {"id": "LIVE-03", "answer": "Tavily provides both search and extract REST endpoints for AI agents.", "generated_at": "2026-01-01", "expected": "confirmed"},
        {"id": "LIVE-04", "answer": "I think dark mode looks much better than light mode.", "generated_at": "2026-01-01", "expected": "not_applicable"},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = FreshGatePipeline(
            extractor=ClaimExtractor(llm_client=OpenAILLMClient(api_key=llm_key, request_type="extraction")),
            verifier=ClaimVerifier(tavily_client=TavilySearchClient(api_key=tav_key), judge_llm=OpenAILLMClient(api_key=llm_key, request_type="judging")),
            cache=SQLiteClaimCache(db_path=str(Path(tmp) / "live_cache.db")),
            history_store=SQLiteFeatureStore(db_path=str(Path(tmp) / "live_features.db")),
        )
        rows = []
        try:
            for idx, lc in enumerate(live_cases):
                if idx > 0:
                    # Respect Groq 8,000 TPM minute budget between sequential live evaluations
                    await asyncio.sleep(10)
                t0 = time.perf_counter()
                res = await pipeline.verify(lc["answer"], generated_at=lc["generated_at"], mode="standard", bypass_cache=True)
                lat = round((time.perf_counter() - t0) * 1000, 1)
                c = res.claims[0] if res.claims else None
                rows.append({
                    "id": lc["id"],
                    "answer": lc["answer"],
                    "expected_hint": lc["expected"],
                    "status": res.status,
                    "verdict": c.verdict if c else None,
                    "canonical_verdict": c.canonical_verdict if c else ("NOT_APPLICABLE" if res.status == "no_claims_detected" else None),
                    "freshness_score": c.score if c else None,
                    "api_calls": res.summary.api_calls,
                    "estimated_credits": res.summary.estimated_credits,
                    "latency_ms": lat,
                    "retrieved_at": utc_now_iso(),
                    "sources": [s.url for s in (c.sources if c else [])[:3]],
                })
        finally:
            await pipeline.verifier.tavily_client.aclose()
        return {"skipped": False, "timestamp": utc_now_iso(), "cases": rows}


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run FreshGate 2.0 3-level evaluation suite")
    parser.add_argument("--live", action="store_true", help="Also run Level 3 live API evaluation")
    args = parser.parse_args()

    dev_items = json.loads((ROOT / "bench" / "dataset_v2_dev.json").read_text(encoding="utf-8"))
    heldout_items = json.loads((ROOT / "bench" / "dataset_v2_heldout.json").read_text(encoding="utf-8"))

    l1_dev = run_level1_deterministic(dev_items)
    l1_held = run_level1_deterministic(heldout_items)
    l2_dev = await run_level2_pipeline(dev_items)
    l2_held = await run_level2_pipeline(heldout_items)
    l3_live = await run_level3_live() if args.live else {"skipped": True, "reason": "--live flag omitted"}

    out = {
        "generated_at": utc_now_iso(),
        "dataset_sizes": {"dev": len(dev_items), "heldout": len(heldout_items), "total": len(dev_items) + len(heldout_items)},
        "level_1_deterministic_dev": l1_dev,
        "level_1_deterministic_heldout": l1_held,
        "level_2_pipeline_dev": l2_dev,
        "level_2_pipeline_heldout": l2_held,
        "level_3_live": l3_live,
    }
    out_path = ROOT / "bench" / "v2_benchmark_results.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Level 1 Held-Out: acc={l1_held['accuracy']:.4f}, macro_f1={l1_held['macro_f1']:.4f}, fvr={l1_held['false_verification_rate']:.4f}, fab_accepted={l1_held['fabricated_quotes_accepted']}")
    print(f"Level 2 Held-Out: acc={l2_held['accuracy']:.4f}, macro_f1={l2_held['macro_f1']:.4f}, fvr={l2_held['false_verification_rate']:.4f}, fab_accepted={l2_held['fabricated_quotes_accepted']}, p50={l2_held['median_latency_ms']}ms, p95={l2_held['p95_latency_ms']}ms")


if __name__ == "__main__":
    asyncio.run(main())
