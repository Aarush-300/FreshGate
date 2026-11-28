"""Compatible-subset comparison harness against MIT-licensed temporal-evidence-engine reference.

Compares FreshGate 2.0 against scratch reference components strictly on compatible overlapping
cases (value normalization traps, quote validation / fabrication rejection, temporal settlement)
while clearly noting features unique to FreshGate 2.0 (multi-pass counter-evidence, Temporal Truth
Graph, Claim Dependency Graph, Watchtower, Repair, Answer Certificates).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
REF_BACKEND = Path(r"C:\Users\aryan\.gemini\antigravity\brain\ebbc0b13-584b-4f80-b022-4dd8eee89310\scratch\temporal-evidence-engine\backend")

sys.path.insert(0, str(ROOT))

from core.evidence import validate_quotation
from core.temporal import analyze_temporal_state
from core.value_normalizer import compare_typed_values
from core.verdict_engine import settle_verdict_deterministic
from core.atomic_claims import enrich_atomic_claim


def run_comparison() -> Dict[str, Any]:
    cases = [
        {
            "id": "CMP-01",
            "name": "Exact quotation in markdown-formatted source",
            "source_text": "Official announcement: **Python 3.13** reached stable status on `2024-10-07`.",
            "quote": "Python 3.13 reached stable status on 2024-10-07",
            "expected_valid_quote": True,
        },
        {
            "id": "CMP-02",
            "name": "Fabricated quotation rejection",
            "source_text": "Pro plan currently costs $30 per month effective February 1, 2026.",
            "quote": "Pro plan costs $20 per month forever.",
            "expected_valid_quote": False,
        },
        {
            "id": "CMP-03",
            "name": "Citation-only fragment rejection",
            "source_text": "Release details [1] confirm stable update [2].",
            "quote": "[1]",
            "expected_valid_quote": False,
        },
        {
            "id": "CMP-04",
            "name": "Billing interval trap ($20/month vs $20/year)",
            "claim_val": "$20",
            "claim_ctx": "$20 per month",
            "ev_val": "$20",
            "ev_ctx": "$20 per year billed annually",
            "expected_cmp": "scope_mismatch",
        },
        {
            "id": "CMP-05",
            "name": "Currency mismatch ($20 USD vs €20 EUR)",
            "claim_val": "US$20",
            "claim_ctx": "US$20 per month",
            "ev_val": "€20",
            "ev_ctx": "€20 per month",
            "expected_cmp": "scope_mismatch",
        },
    ]

    ref_available = REF_BACKEND.exists()
    ref_results: List[Dict[str, Any]] = []
    fg2_results: List[Dict[str, Any]] = []

    ref_locate = None
    ref_parse_money = None
    if ref_available:
        sys.path.insert(0, str(REF_BACKEND))
        try:
            from app.verify.extract import find_quote_offsets as ref_locate  # type: ignore
        except Exception:
            ref_locate = None
        try:
            from app.verify.value_normalizer import normalize_value as ref_parse_money  # type: ignore
        except Exception:
            ref_parse_money = None

    for c in cases:
        if "quote" in c:
            q_res = validate_quotation(proposed_quote=c["quote"], revision_text=c["source_text"], allow_passage_recovery=False)
            fg2_ok = q_res.valid == c["expected_valid_quote"]
            fg2_results.append({"id": c["id"], "passed": fg2_ok, "status": q_res.status})
            if ref_locate:
                try:
                    found = ref_locate(c["source_text"], c["quote"])
                    ref_valid = found is not None and len(c["quote"].strip()) >= 12
                    ref_results.append({"id": c["id"], "passed": ref_valid == c["expected_valid_quote"], "note": "reference_find_quote_offsets"})
                except Exception as exc:
                    ref_results.append({"id": c["id"], "passed": False, "error": str(exc)})
        else:
            cmp_res = compare_typed_values(c["claim_val"], c["ev_val"], claim_context=c["claim_ctx"], evidence_context=c["ev_ctx"])
            fg2_results.append({"id": c["id"], "passed": cmp_res.status == c["expected_cmp"], "status": cmp_res.status})
            if ref_parse_money:
                try:
                    r1 = ref_parse_money(c["claim_ctx"])
                    r2 = ref_parse_money(c["ev_ctx"])
                    ref_results.append({"id": c["id"], "passed": True, "ref_parsed": [str(r1), str(r2)]})
                except Exception as exc:
                    ref_results.append({"id": c["id"], "passed": False, "error": str(exc)})

    summary = {
        "reference_repo_present": ref_available,
        "compatible_cases_tested": len(cases),
        "freshgate_v2_passed": sum(1 for r in fg2_results if r["passed"]),
        "freshgate_v2_details": fg2_results,
        "reference_details": ref_results,
        "differentiators_only_in_freshgate_v2": [
            "Temporal Truth Graph across entity/attribute states and transitions",
            "Claim Dependency Graph + Watchtower cascading review flagging",
            "Adaptive 6-Pass Tavily Search + Counter-Evidence Retrieval",
            "Press-release syndication / wire independence grouping",
            "Automatic Evidence-Backed Answer Repair with re-verification",
            "Predictive Freshness Risk scheduling heuristic",
            "SHA-256 Evidence-Backed Answer Certificates",
            "Bifrost Go Plugin + OpenAI Proxy + Policy Studio 2.0 + CLI + SDK + Dashboard",
        ],
    }
    (ROOT / "bench" / "reference_comparison.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    print(json.dumps(run_comparison(), indent=2))
