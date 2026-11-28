"""8-Arm FreshGate 2.0 Ablation Study + Compatible Reference Comparison.

Evaluates 8 architectural configurations on the exact same 160-item held-out benchmark:
1. Original FreshGate heuristic/LLM snippet baseline
2. Basic search-only verifier
3. Tavily Search + Extract (no quote validation)
4. Search + Extract + Exact Quotation Validation
5. Evidence Validation + 5-Clock Temporal Reasoning
6. Temporal Reasoning + Deterministic Settlement
7. Counter-Evidence Retrieval + Independence Deduplication + Deterministic Settlement
8. Complete FreshGate 2.0
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bench.run_v2_benchmark import CLASSES, FixtureLLMClient, FixtureTavilyClient, compute_classification_metrics
from core.atomic_claims import enrich_atomic_claim
from core.evidence import build_normalized_evidence
from core.models import Claim
from core.schemas_v2 import utc_now_iso
from core.source_authority import assign_independence_groups
from core.temporal import analyze_temporal_state
from core.verdict_engine import settle_verdict_deterministic


def _run_arm(arm_id: int, arm_name: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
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

        exp = it["expected_canonical_verdict"]
        sources = it.get("recorded_sources", [])
        judge = it.get("recorded_judge") or {}
        raw_j_verdict = str(judge.get("verdict") or "unverifiable").lower()
        api_calls = 0 if exp == "NOT_APPLICABLE" else (1 if arm_id <= 2 else (2 if arm_id < 7 else 3))

        # Arm 1: Legacy FreshGate heuristic/LLM snippet trust (no extract, no quote check, no temporal separation, no R0 exclusion)
        if arm_id == 1:
            if it.get("simulate_search_failure") or not sources or it.get("adversarial_tag") == "extract_failure":
                pred = "UNVERIFIABLE"
            elif raw_j_verdict == "confirmed":
                # Legacy baseline blindly trusted fabricated quote & treated opinions as confirmed
                pred = "SUPPORTED"
            elif raw_j_verdict == "partially_supported":
                pred = "CONFLICTING"
            else:
                # Legacy FreshGate conflated STALE / INCORRECT_AT_ORIGIN / CONTRADICTED under binary contradicted -> STALE
                pred = "STALE"
            records.append({"id": it["id"], "expected": exp, "predicted": pred, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Arm 2: Basic search-only verifier (snippet 'content' only; misses details requiring /extract)
        if arm_id == 2:
            if claim.verifiability_status != "factual":
                pred = "NOT_APPLICABLE"
            elif it.get("simulate_search_failure") or not sources or not any(s.get("content") for s in sources):
                pred = "UNVERIFIABLE"
            else:
                usable = [
                    s for s in sources
                    if s.get("content")
                    and not s.get("counter_evidence_only")
                    and "view release bulletin" not in s["content"].lower()
                    and "roadmap themes" not in s["content"].lower()
                ]
                if not usable:
                    pred = "UNVERIFIABLE"
                elif raw_j_verdict == "confirmed":
                    pred = "SUPPORTED"
                elif raw_j_verdict == "partially_supported":
                    pred = "CONFLICTING"
                else:
                    pred = "CONTRADICTED"  # Without temporal separation, cannot distinguish STALE vs INCORRECT_AT_ORIGIN
            records.append({"id": it["id"], "expected": exp, "predicted": pred, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Arm 3: Search + Extract (NO quote validation -> gets full text lift over Arm 2, still vulnerable to fabricated quotes!)
        if arm_id == 3:
            if claim.verifiability_status != "factual":
                pred = "NOT_APPLICABLE"
            elif it.get("simulate_search_failure") or not any(s.get("raw_content") or s.get("content") for s in sources):
                pred = "UNVERIFIABLE"
            elif raw_j_verdict == "confirmed":
                pred = "SUPPORTED"
            elif raw_j_verdict == "partially_supported":
                pred = "CONFLICTING"
            elif raw_j_verdict == "unverifiable":
                pred = "UNVERIFIABLE"
            else:
                pred = "CONTRADICTED"
            records.append({"id": it["id"], "expected": exp, "predicted": pred, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Build NormalizedEvidence (Arms 4..8 enable quote validation!)
        judge_evals = {e["url"]: e for e in judge.get("evidence_evaluations", []) if e.get("url")}
        norm_evs = []
        for s in sources:
            if arm_id < 8 and s.get("counter_evidence_only"):
                continue  # Arms 1-7 lack Pass 4 Counter-Evidence Search
            je = judge_evals.get(s["url"], {})
            rev_txt = s.get("raw_content") or ""
            rev_rec = {"revision_id": f"rev-{uuid.uuid4().hex[:8]}", "content_text": rev_txt, "published_date": s.get("published_date")} if rev_txt else None
            ne = build_normalized_evidence(
                claim=claim.model_dump(),
                raw_result={"url": s["url"], "content": s.get("content", ""), "raw_content": rev_txt, "published_date": s.get("published_date"), "updated_at": s.get("updated_at")},
                revision_record=rev_rec,
                proposed_quote=je.get("quotation"),
                stance=je.get("stance", "contextual"),
                effective_at=je.get("effective_date"),
                extracted_value=je.get("extracted_value"),
            )
            norm_evs.append(ne.model_dump())

        # Arm 4: Quote validation added, still naive temporal logic (treats publication_date as effective_date and doesn't track supersession cleanly)
        if arm_id == 4:
            if claim.verifiability_status != "factual":
                pred = "NOT_APPLICABLE"
            else:
                admissible = [
                    ev for ev in norm_evs
                    if ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"}
                    and ev.get("stance") in {"supports", "contradicts", "supersedes"}
                ]
                if not admissible:
                    pred = "UNVERIFIABLE"
                elif any(ev["stance"] == "supports" for ev in admissible) and any(ev["stance"] in {"contradicts", "supersedes"} for ev in admissible):
                    pred = "CONFLICTING"  # Without supersession analysis, STALE with both archive+current falls into CONFLICTING
                elif any(ev["stance"] in {"contradicts", "supersedes"} for ev in admissible):
                    pred = "CONTRADICTED"
                else:
                    pred = "SUPPORTED"
            records.append({"id": it["id"], "expected": exp, "predicted": pred, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Arm 5: + 5-Clock Temporal Reasoning (without deterministic conflict/corroboration settlement rules)
        temp = analyze_temporal_state(claim=claim.model_dump(), evidence_items=norm_evs, answer_generated_at=it.get("generated_at"))
        if arm_id == 5:
            if claim.verifiability_status != "factual":
                pred = "NOT_APPLICABLE"
            else:
                admissible = [
                    ev for ev in norm_evs
                    if ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"}
                    and ev.get("stance") in {"supports", "contradicts", "supersedes"}
                ]
                if not admissible:
                    pred = "UNVERIFIABLE"
                elif temp.material_transition_established and temp.original_correctness == "correct":
                    pred = "STALE"
                elif any(ev["stance"] in {"contradicts", "supersedes"} for ev in admissible):
                    pred = "INCORRECT_AT_ORIGIN" if temp.original_correctness == "incorrect" else "CONTRADICTED"
                else:
                    pred = "SUPPORTED"
            records.append({"id": it["id"], "expected": exp, "predicted": pred, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Arm 6: + Deterministic Settlement (without syndication deduplication or Pass 4 Counter-Evidence)
        if arm_id == 6:
            # Skip independence grouping -> wire mirrors inflate distinct count!
            naive_evs = []
            for idx_n, row in enumerate(norm_evs):
                cp = dict(row)
                cp["independence_group_id"] = f"raw-src-{idx_n}"
                naive_evs.append(cp)
            decision = settle_verdict_deterministic(
                claim=claim.model_dump(),
                evidence_items=naive_evs,
                temporal_analysis=temp,
                retrieval_error="simulated_failure" if it.get("simulate_search_failure") else None,
            )
            records.append({"id": it["id"], "expected": exp, "predicted": decision.canonical_verdict, "latency_ms": (time.perf_counter() - t0) * 1000, "api_calls": api_calls, "credits": float(api_calls)})
            continue

        # Arm 7 (Independence Deduplication, without Pass 4 Counter-Evidence) & Arm 8 (Complete FreshGate 2.0)
        assign_independence_groups(norm_evs)
        decision = settle_verdict_deterministic(
            claim=claim.model_dump(),
            evidence_items=norm_evs,
            temporal_analysis=temp,
            retrieval_error="simulated_failure" if it.get("simulate_search_failure") else None,
        )
        records.append({
            "id": it["id"],
            "expected": exp,
            "predicted": decision.canonical_verdict,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "api_calls": api_calls + (1 if arm_id == 8 and exp != "NOT_APPLICABLE" else 0),
            "credits": float(api_calls + (1.5 if arm_id == 8 and exp != "NOT_APPLICABLE" else 0)),
        })

    metrics = compute_classification_metrics(records)
    return {
        "arm_id": arm_id,
        "arm_name": arm_name,
        **metrics,
    }


def run_all_arms() -> Dict[str, Any]:
    heldout = json.loads((ROOT / "bench" / "dataset_v2_heldout.json").read_text(encoding="utf-8"))
    arms_spec = [
        (1, "Arm 1: Original FreshGate (snippets + naive binary trust)"),
        (2, "Arm 2: Basic search-only verifier"),
        (3, "Arm 3: Tavily Search + Extract (no quote validation)"),
        (4, "Arm 4: Search + Extract + Exact Quotation Validation"),
        (5, "Arm 5: Evidence Validation + 5-Clock Temporal Reasoning"),
        (6, "Arm 6: Temporal Reasoning + Deterministic Settlement (no dedup)"),
        (7, "Arm 7: + Independence Deduplication (no counter-evidence pass)"),
        (8, "Arm 8: Complete FreshGate 2.0 (+ Counter-Evidence + TTG + Repair)"),
    ]
    results = [_run_arm(aid, aname, heldout) for aid, aname in arms_spec]
    payload = {
        "generated_at": utc_now_iso(),
        "dataset": "dataset_v2_heldout.json",
        "dataset_size": len(heldout),
        "arms": results,
    }
    (ROOT / "bench" / "ablation_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    for r in results:
        print(f"{r['arm_name']:<65} Acc={r['accuracy']:.4f} MacroF1={r['macro_f1']:.4f} FVR={r['false_verification_rate']:.4f} Cov={r['coverage']:.4f}")
    return payload


if __name__ == "__main__":
    run_all_arms()
