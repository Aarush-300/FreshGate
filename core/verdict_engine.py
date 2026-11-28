"""Deterministic Verdict Settlement Engine (Rules R0-R7) for FreshGate 2.0.

LLM components may parse, extract, search, and propose evidence stances or values, but final
verdicts are strictly gated by conventional deterministic code checking quote validation,
admissibility, source authority, independence, conflict resolution, and temporal precedence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core.schemas_v2 import AppliedRuleRecord, CanonicalVerdict, map_canonical_to_legacy_verdict
from core.source_authority import count_independent_sources
from core.temporal import TemporalAnalysisResult


@dataclass
class SettlementDecision:
    canonical_verdict: CanonicalVerdict
    legacy_verdict: str
    reason_code: str
    rule_id: str
    applied_rules: List[AppliedRuleRecord]
    evidence_sufficiency: Dict[str, Any]
    explanation: str
    suggested_current_value: Optional[Any] = None


def settle_verdict_deterministic(
    *,
    claim: Dict[str, Any],
    evidence_items: List[Dict[str, Any]],
    temporal_analysis: TemporalAnalysisResult,
    budget_exhausted: bool = False,
    retrieval_error: Optional[str] = None,
    require_extracted_for_complex: bool = False,
    min_authority_for_single_source: float = 0.85,
) -> SettlementDecision:
    """Deterministically settle final claim verdict across admissible, quote-validated evidence."""
    applied_rules: List[AppliedRuleRecord] = []

    verifiability = str(claim.get("verifiability_status") or "factual").lower()
    ctype = str(claim.get("type") or "general").lower()

    # R0: Non-verifiable statements are NOT_APPLICABLE
    if verifiability in {"opinion", "prediction", "hypothetical", "creative", "subjective", "non_verifiable"} or ctype in {
        "opinion",
        "prediction",
        "hypothetical",
        "creative",
        "subjective",
        "non_verifiable",
    }:
        applied_rules.append(
            AppliedRuleRecord(
                rule_id="R0_NOT_APPLICABLE",
                rule_name="Non-verifiable claim exclusion",
                matched=True,
                reason=f"Statement classified as non-verifiable ({verifiability}); excluded from factual verification.",
            )
        )
        return SettlementDecision(
            canonical_verdict="NOT_APPLICABLE",
            legacy_verdict=map_canonical_to_legacy_verdict("NOT_APPLICABLE"),
            reason_code="NON_VERIFIABLE_STATEMENT",
            rule_id="R0_NOT_APPLICABLE",
            applied_rules=applied_rules,
            evidence_sufficiency={"sufficient": False, "reason": "not_applicable"},
            explanation=f"Not an objectively verifiable factual claim ({verifiability}).",
        )
    applied_rules.append(
        AppliedRuleRecord(rule_id="R0_NOT_APPLICABLE", rule_name="Non-verifiable claim exclusion", matched=False, reason="Claim is factual")
    )

    # Filter strictly admissible evidence: reject fabricated quotes or explicit policy rejections
    admissible: List[Dict[str, Any]] = []
    rejected_count = 0
    for ev in evidence_items:
        q_stat = ev.get("quote_validation_status")
        stance = ev.get("stance")
        if q_stat == "rejected_fabricated" or stance == "invalid":
            rejected_count += 1
            continue
        if stance not in {"supports", "contradicts", "supersedes"}:
            continue
        if q_stat == "unvalidated_no_content":
            rejected_count += 1
            continue
        admissible.append(ev)

    supporting = [ev for ev in admissible if ev.get("stance") == "supports"]
    contradicting = [ev for ev in admissible if ev.get("stance") in {"contradicts", "supersedes"}]

    sup_groups = count_independent_sources(admissible, stance="supports")
    con_groups = count_independent_sources(contradicting)
    sup_primary = any(ev.get("is_primary") or float(ev.get("authority_score") or 0) >= min_authority_for_single_source for ev in supporting)
    con_primary = any(ev.get("is_primary") or float(ev.get("authority_score") or 0) >= min_authority_for_single_source for ev in contradicting)
    has_full_extract_support = any(ev.get("quote_validation_status") in {"exact_match", "normalized_match"} for ev in supporting)
    has_full_extract_contra = any(ev.get("quote_validation_status") in {"exact_match", "normalized_match"} for ev in contradicting)

    sufficiency = {
        "total_evidence": len(evidence_items),
        "admissible_count": len(admissible),
        "rejected_count": rejected_count,
        "supporting_count": len(supporting),
        "contradicting_count": len(contradicting),
        "independent_supporting_groups": sup_groups,
        "independent_contradicting_groups": con_groups,
        "has_primary_support": sup_primary,
        "has_primary_contradiction": con_primary,
        "has_full_extract_support": has_full_extract_support,
        "has_full_extract_contradiction": has_full_extract_contra,
        "budget_exhausted": budget_exhausted,
        "retrieval_error": retrieval_error,
    }

    # R1: No admissible validated evidence -> UNVERIFIABLE (never fabricate verdicts)
    if not admissible:
        reason = "ALL_EVIDENCE_REJECTED" if rejected_count > 0 else ("RETRIEVAL_ERROR" if retrieval_error else ("BUDGET_EXHAUSTED" if budget_exhausted else "INSUFFICIENT_EVIDENCE"))
        applied_rules.append(
            AppliedRuleRecord(
                rule_id="R1_NO_ADMISSIBLE_EVIDENCE",
                rule_name="Admissible evidence gate",
                matched=True,
                reason=f"Zero admissible validated evidence items ({rejected_count} rejected, retrieval_error={retrieval_error}).",
            )
        )
        return SettlementDecision(
            canonical_verdict="UNVERIFIABLE",
            legacy_verdict="unverifiable",
            reason_code=reason,
            rule_id="R1_NO_ADMISSIBLE_EVIDENCE",
            applied_rules=applied_rules,
            evidence_sufficiency=sufficiency,
            explanation=(
                f"Retrieved {len(evidence_items)} evidence items. None supplied an eligible passage supporting "
                f"or contradicting the complete claim. Rejected items: {rejected_count}."
                if evidence_items else "The search returned no eligible source passages for this claim."
            ),
        )
    applied_rules.append(
        AppliedRuleRecord(rule_id="R1_NO_ADMISSIBLE_EVIDENCE", rule_name="Admissible evidence gate", matched=False, reason=f"{len(admissible)} admissible items")
    )

    # Extract candidate replacement value from strongest contradicting evidence if present
    suggested_val = None
    for ev in sorted(contradicting, key=lambda r: (bool(r.get("is_primary")), float(r.get("authority_score") or 0)), reverse=True):
        if ev.get("extracted_value") is not None:
            suggested_val = ev["extracted_value"]
            break

    # R2: Unresolvable conflict between independent authoritative sources without clear temporal supersession
    if supporting and contradicting and not temporal_analysis.material_transition_established:
        sup_max_auth = max(float(ev.get("authority_score") or 0) for ev in supporting)
        con_max_auth = max(float(ev.get("authority_score") or 0) for ev in contradicting)
        # If one side clearly holds primary official authority and the other is strictly low community/unknown (<0.5), resolve cleanly; otherwise CONFLICTING
        if not ((sup_primary and not con_primary and con_max_auth < 0.5) or (con_primary and not sup_primary and sup_max_auth < 0.5)):
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R2_UNRESOLVED_CONFLICT",
                    rule_name="Credible conflicting evidence resolution",
                    matched=True,
                    reason=f"Supporting ({sup_groups} groups, max_auth={sup_max_auth:.2f}) and contradicting ({con_groups} groups, max_auth={con_max_auth:.2f}) conflict without established supersession.",
                )
            )
            return SettlementDecision(
                canonical_verdict="CONFLICTING",
                legacy_verdict="partially_supported",
                reason_code="CONFLICTING_CREDIBLE_EVIDENCE",
                rule_id="R2_UNRESOLVED_CONFLICT",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation="Credible independent sources conflict and temporal supersession could not be definitively established.",
                suggested_current_value=suggested_val,
            )
    applied_rules.append(
        AppliedRuleRecord(rule_id="R2_UNRESOLVED_CONFLICT", rule_name="Credible conflicting evidence resolution", matched=False, reason="No unresolved conflict")
    )

    # Decide effective opposing vs supporting dominance after authority check
    if contradicting and (
        not supporting
        or temporal_analysis.material_transition_established
        or (con_primary and not sup_primary)
    ):
        if require_extracted_for_complex and not has_full_extract_contra and not con_primary:
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R1B_EXTRACT_GATE",
                    rule_name="Full extract gate for complex contradictions",
                    matched=True,
                    reason="Non-primary snippet-only contradiction cannot override complex factual claim without full extraction.",
                )
            )
            return SettlementDecision(
                canonical_verdict="UNVERIFIABLE",
                legacy_verdict="unverifiable",
                reason_code="EXTRACT_REQUIRED_FOR_CONTRADICTION",
                rule_id="R1B_EXTRACT_GATE",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation="Contradiction lacked primary authority or full source extraction; abstaining.",
            )

        # R3: STALE (Historical correctness established + material transition)
        if temporal_analysis.material_transition_established and temporal_analysis.original_correctness == "correct":
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R3_STALE_TRANSITION",
                    rule_name="Historical truth + material factual transition",
                    matched=True,
                    reason=temporal_analysis.rationale,
                )
            )
            eff_note = f" (effective {temporal_analysis.effective_change_date})" if temporal_analysis.effective_change_date else ""
            return SettlementDecision(
                canonical_verdict="STALE",
                legacy_verdict="contradicted",
                reason_code="MATERIAL_FACT_CHANGED",
                rule_id="R3_STALE_TRANSITION",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation=f"Claim was historically supported at generation time, but reliable evidence establishes a material change{eff_note}.",
                suggested_current_value=suggested_val,
            )
        applied_rules.append(
            AppliedRuleRecord(rule_id="R3_STALE_TRANSITION", rule_name="Historical truth + material factual transition", matched=False, reason="Transition after origin not established")
        )

        # R4: INCORRECT_AT_ORIGIN (Proven false already at generation date / closed historical error)
        if temporal_analysis.original_correctness == "incorrect":
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R4_INCORRECT_AT_ORIGIN",
                    rule_name="Originally incorrect at generation timestamp",
                    matched=True,
                    reason=temporal_analysis.rationale,
                )
            )
            return SettlementDecision(
                canonical_verdict="INCORRECT_AT_ORIGIN",
                legacy_verdict="contradicted",
                reason_code="FALSE_AT_GENERATION_TIME",
                rule_id="R4_INCORRECT_AT_ORIGIN",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation="Evidence establishes this claim was already incorrect when originally generated.",
                suggested_current_value=suggested_val,
            )
        applied_rules.append(
            AppliedRuleRecord(rule_id="R4_INCORRECT_AT_ORIGIN", rule_name="Originally incorrect at generation timestamp", matched=False, reason="Pre-origin falsity not established")
        )

        # R5: CONTRADICTED (Current evidence contradicts claim, historical truth unknown)
        applied_rules.append(
            AppliedRuleRecord(
                rule_id="R5_CURRENT_CONTRADICTION",
                rule_name="Current contradiction without historical provenance",
                matched=True,
                reason="Current admissible evidence contradicts claim; origin correctness remains unknown.",
            )
        )
        return SettlementDecision(
            canonical_verdict="CONTRADICTED",
            legacy_verdict="contradicted",
            reason_code="CONTRADICTED_ORIGIN_UNKNOWN",
            rule_id="R5_CURRENT_CONTRADICTION",
            applied_rules=applied_rules,
            evidence_sufficiency=sufficiency,
            explanation="Current validated evidence contradicts the claim, while historical correctness at generation time could not be established.",
            suggested_current_value=suggested_val,
        )

    # R6: SUPPORTED
    if supporting:
        # Enforce full extract check if caller requires extracted proof on complex non-primary evidence
        if require_extracted_for_complex and not has_full_extract_support and not sup_primary:
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R6A_EXTRACT_GATE",
                    rule_name="Support extraction sufficiency gate",
                    matched=True,
                    reason="Complex claim lacks primary authority or full webpage extraction.",
                )
            )
            return SettlementDecision(
                canonical_verdict="UNVERIFIABLE",
                legacy_verdict="unverifiable",
                reason_code="EXTRACT_REQUIRED_FOR_SUPPORT",
                rule_id="R6A_EXTRACT_GATE",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation="Snippet-only non-primary evidence insufficient for full support verdict.",
            )

        sufficient_corroboration = (
            sup_primary
            or sup_groups >= 2
            or (
                len(supporting) == 1
                and not str(supporting[0].get("independence_group_id") or "").startswith("grp-wire-")
                and float(supporting[0].get("evidence_quality") or 0) >= 0.45
            )
        )
        if not sufficient_corroboration:
            applied_rules.append(
                AppliedRuleRecord(
                    rule_id="R6B_CORROBORATION_GATE",
                    rule_name="Primary or multi-source independence gate",
                    matched=True,
                    reason=f"Only {sup_groups} independent low-authority source(s); insufficient to certify SUPPORTED.",
                )
            )
            return SettlementDecision(
                canonical_verdict="UNVERIFIABLE",
                legacy_verdict="unverifiable",
                reason_code="INSUFFICIENT_CORROBORATION",
                rule_id="R6B_CORROBORATION_GATE",
                applied_rules=applied_rules,
                evidence_sufficiency=sufficiency,
                explanation="Single low-authority non-primary source cannot establish definitive support.",
            )

        applied_rules.append(
            AppliedRuleRecord(
                rule_id="R6_SUPPORTED",
                rule_name="Admissible support established",
                matched=True,
                reason=f"Supported by {sup_groups} independent source group(s) (primary={sup_primary}, extracted={has_full_extract_support}).",
            )
        )
        return SettlementDecision(
            canonical_verdict="SUPPORTED",
            legacy_verdict="confirmed",
            reason_code="VALIDATED_SUPPORT",
            rule_id="R6_SUPPORTED",
            applied_rules=applied_rules,
            evidence_sufficiency=sufficiency,
            explanation="Claim is supported by quote-validated, authoritative or corroborated evidence.",
        )

    # R7: Default safe abstention
    applied_rules.append(
        AppliedRuleRecord(
            rule_id="R7_ABSTAIN",
            rule_name="Default abstention fallback",
            matched=True,
            reason="No deterministic rule satisfied a definitive status.",
        )
    )
    return SettlementDecision(
        canonical_verdict="UNVERIFIABLE",
        legacy_verdict="unverifiable",
        reason_code="DEFAULT_ABSTENTION",
        rule_id="R7_ABSTAIN",
        applied_rules=applied_rules,
        evidence_sufficiency=sufficiency,
        explanation="Insufficient admissible evidence to assign a definitive verdict.",
    )
