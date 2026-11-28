"""Structured Verification Decision Trace builder for FreshGate 2.0 (no hidden chain-of-thought)."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from core.schemas_v2 import AppliedRuleRecord, DecisionTraceRecord, ENGINE_VERSION, RULE_VERSION


def build_decision_trace(
    *,
    claim: Dict[str, Any],
    search_executions: List[Dict[str, Any]],
    evidence_items: List[Dict[str, Any]],
    independence_groups: Dict[str, List[str]],
    applied_rules: List[AppliedRuleRecord],
    evidence_sufficiency: Dict[str, Any],
    temporal_analysis: Dict[str, Any],
    canonical_verdict: str,
    legacy_verdict: str,
    reason_code: str,
    score_bundle: Dict[str, Any],
    freshness_risk: Dict[str, Any],
    policy: Optional[Dict[str, Any]] = None,
) -> DecisionTraceRecord:
    """Create a complete structured audit record explaining why FreshGate reached its verdict."""
    considered: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    rejection_reasons: List[str] = []
    validated_quotes: List[Dict[str, Any]] = []
    stances: Dict[str, int] = {}
    authorities: List[Dict[str, Any]] = []

    for ev in evidence_items:
        st = str(ev.get("stance") or "contextual")
        stances[st] = stances.get(st, 0) + 1
        summary_entry = {
            "evidence_id": ev.get("evidence_id"),
            "url": ev.get("canonical_url") or ev.get("original_url"),
            "domain": ev.get("domain"),
            "source_type": ev.get("source_type"),
            "stance": st,
            "quote_validation_status": ev.get("quote_validation_status"),
            "source_revision_id": ev.get("source_revision_id"),
            "independence_group_id": ev.get("independence_group_id"),
        }
        if ev.get("quote_validation_status") == "rejected_fabricated" or ev.get("stance") == "invalid" or ev.get("rejection_reason"):
            reason = str(ev.get("rejection_reason") or ev.get("quote_validation_status") or "rejected")
            rejected.append({**summary_entry, "reason": reason})
            if reason not in rejection_reasons:
                rejection_reasons.append(reason)
        else:
            considered.append(summary_entry)

        if ev.get("quotation") and ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"}:
            validated_quotes.append({
                "evidence_id": ev.get("evidence_id"),
                "quotation": ev.get("quotation"),
                "offsets": ev.get("quotation_offsets"),
                "validation_status": ev.get("quote_validation_status"),
                "revision_id": ev.get("source_revision_id"),
            })

        authorities.append({
            "evidence_id": ev.get("evidence_id"),
            "domain": ev.get("domain"),
            "is_primary": bool(ev.get("is_primary")),
            "authority_tier": ev.get("authority_tier"),
            "authority_score": ev.get("authority_score"),
        })

    return DecisionTraceRecord(
        trace_id=f"trc-{uuid.uuid4().hex[:16]}",
        claim_id=str(claim.get("id") or "c1"),
        normalized_claim=str(claim.get("normalized_text") or claim.get("text") or ""),
        volatility_class=claim.get("volatility_class") or "moderately_volatile",  # type: ignore[arg-type]
        verification_mode=claim.get("verification_mode") or "standard",  # type: ignore[arg-type]
        queries_executed=[
            {
                "pass_name": sx.get("pass_name"),
                "query": sx.get("query"),
                "provider": sx.get("provider"),
                "status": sx.get("status"),
                "cache_status": sx.get("cache_status"),
                "result_count": sx.get("result_count"),
                "duration_ms": sx.get("duration_ms"),
            }
            for sx in search_executions
        ],
        sources_considered=considered,
        sources_rejected=rejected,
        rejection_reasons=rejection_reasons,
        validated_quotations=validated_quotes,
        evidence_stances=stances,
        temporal_events=list(claim.get("temporal_events") or []),
        authority_assessments=authorities,
        independence_groups=independence_groups,
        applied_rules=applied_rules,
        evidence_sufficiency=evidence_sufficiency,
        temporal_analysis=temporal_analysis,
        final_canonical_verdict=canonical_verdict,  # type: ignore[arg-type]
        legacy_verdict=legacy_verdict,
        reason_code=reason_code,
        freshness_score=int(score_bundle.get("freshness_score", 50)),
        evidence_quality=float(score_bundle.get("evidence_quality", 0.0)),
        verification_confidence=float(score_bundle.get("verification_confidence", 0.0)),
        freshness_risk=float(freshness_risk.get("risk_score", 0.5)),
        applied_policy=policy,
        engine_version=ENGINE_VERSION,
        rule_version=RULE_VERSION,
    )
