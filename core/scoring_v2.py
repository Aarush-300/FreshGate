"""Explainable FreshGate 2.0 scoring engine separating freshness, evidence quality, confidence, and risk.

Fixes legacy scoring defects:
1. Never equates raw source count with source agreement.
2. Never penalizes static or historical facts solely for publication age.
3. Never treats UNVERIFIABLE claims with low evidence quality as definitively stale.
4. Explicitly labels heuristic verification confidence as ``uncalibrated_heuristic``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.schemas_v2 import CanonicalVerdict
from core.source_authority import count_independent_sources
from core.temporal import parse_flexible_datetime
from core.volatility import get_volatility_profile


def _age_days(date_str: Optional[str]) -> Optional[float]:
    parsed = parse_flexible_datetime(date_str)
    if not parsed:
        return None
    dt, _ = parsed
    now = datetime.now(timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def compute_true_agreement_factor(evidence_items: List[Dict[str, Any]], canonical_verdict: str) -> float:
    """Measure directional agreement across independent source groups rather than raw len(sources)."""
    admissible = [
        ev for ev in evidence_items
        if ev.get("stance") in {"supports", "contradicts", "supersedes"}
        and ev.get("quote_validation_status") != "rejected_fabricated"
    ]
    if not admissible:
        return 0.5
    sup = count_independent_sources(admissible, stance="supports")
    con = count_independent_sources([ev for ev in admissible if ev.get("stance") in {"contradicts", "supersedes"}])
    total = sup + con
    if total == 0:
        return 0.5
    if canonical_verdict == "SUPPORTED":
        ratio = sup / total
        diversity_bonus = 0.15 if sup >= 2 else 0.0
        return round(min(1.0, 0.55 * ratio + 0.30 + diversity_bonus), 4)
    if canonical_verdict in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED"}:
        ratio = con / total
        return round(min(1.0, max(0.1, 0.45 + 0.55 * ratio)), 4)
    if canonical_verdict == "CONFLICTING":
        return 0.25
    return 0.5


def compute_volatility_aware_recency(evidence_items: List[Dict[str, Any]], volatility_class: str) -> float:
    """Compute evidence recency without penalizing static or unchanging facts for old publication dates."""
    profile = get_volatility_profile(
        volatility_class if volatility_class in {"static", "slowly_changing", "moderately_volatile", "highly_volatile", "real_time"} else "moderately_volatile"  # type: ignore[arg-type]
    )
    if profile.max_evidence_age_days is None:
        return 1.0  # Static/historical facts never decay by document age

    ages = []
    for ev in evidence_items:
        # Prefer updated_at or effective_at over published_at when assessing currency
        d = ev.get("updated_at") or ev.get("published_at") or ev.get("effective_at")
        age = _age_days(d)
        if age is not None:
            ages.append(age)
    if not ages:
        return 0.7 if volatility_class == "slowly_changing" else 0.55

    freshest = min(ages)
    max_age = float(profile.max_evidence_age_days)
    if freshest <= max_age * 0.25:
        return 1.0
    if freshest <= max_age:
        return round(max(0.5, 1.0 - 0.5 * (freshest / max_age)), 4)
    overflow = (freshest - max_age) / max(1.0, max_age)
    return round(max(0.2, 0.5 * (0.5 ** min(overflow, 4.0))), 4)


def compute_freshness_dimensions_v2(
    *,
    canonical_verdict: CanonicalVerdict,
    volatility_class: str = "moderately_volatile",
    evidence_items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute separated freshness_score (0-100), evidence_quality (0-1), and heuristic confidence (0-1)."""
    evs = evidence_items or []
    admissible = [ev for ev in evs if ev.get("quote_validation_status") != "rejected_fabricated" and ev.get("stance") != "invalid"]

    if canonical_verdict == "NOT_APPLICABLE":
        return {
            "freshness_score": 100,
            "evidence_quality": 1.0,
            "verification_confidence": 0.95,
            "verification_confidence_label": "uncalibrated_heuristic",
            "components": {
                "truth_alignment": 1.0,
                "temporal_recency": 1.0,
                "source_authority": 1.0,
                "independent_agreement": 1.0,
                "evidence_completeness": 1.0,
            },
            "rationale": "Statement classified as non-verifiable; excluded from staleness penalty.",
        }

    # Evidence quality is computed strictly from evidence properties (not outcome truth)
    if admissible:
        qual_vals = [float(ev.get("evidence_quality") or 0.0) for ev in admissible]
        evidence_quality = round(sum(qual_vals) / len(qual_vals), 4)
        authority = round(max(float(ev.get("authority_score") or 0.0) for ev in admissible), 4)
        has_exact_quote = any(ev.get("quote_validation_status") in {"exact_match", "normalized_match"} for ev in admissible)
        completeness = 1.0 if has_exact_quote else (0.7 if any(ev.get("quotation") for ev in admissible) else 0.4)
    else:
        evidence_quality = 0.0
        authority = 0.0
        completeness = 0.0

    recency = compute_volatility_aware_recency(admissible, volatility_class)
    agreement = compute_true_agreement_factor(admissible, canonical_verdict)

    if canonical_verdict == "SUPPORTED":
        raw_score = 100.0 * (0.45 * 1.0 + 0.20 * authority + 0.15 * agreement + 0.10 * recency + 0.10 * completeness)
        freshness_score = max(65, min(100, int(round(raw_score))))
        confidence = min(0.99, 0.35 + 0.45 * evidence_quality + 0.20 * agreement)
    elif canonical_verdict == "CONFLICTING":
        raw_score = 45.0 + 15.0 * authority
        freshness_score = max(35, min(60, int(round(raw_score))))
        confidence = min(0.85, 0.25 + 0.45 * evidence_quality)
    elif canonical_verdict == "UNVERIFIABLE":
        # Distinct indeterminate mid-band: never labeled definitively stale just for lacking evidence
        freshness_score = max(40, min(55, int(round(45 + 10 * evidence_quality))))
        confidence = min(0.45, 0.10 + 0.35 * evidence_quality)
    elif canonical_verdict == "STALE":
        # Material change after generation -> low freshness, higher penalty with authoritative confirmation
        penalty = int(round(25.0 * authority + 10.0 * completeness))
        freshness_score = max(5, min(32, 35 - penalty + (8 if len(admissible) == 1 and not admissible[0].get("is_primary") else 0)))
        confidence = min(0.98, 0.35 + 0.45 * evidence_quality + 0.20 * agreement)
    elif canonical_verdict in {"INCORRECT_AT_ORIGIN", "CONTRADICTED"}:
        penalty = int(round(25.0 * authority + 10.0 * completeness))
        freshness_score = max(2, min(28, 30 - penalty))
        confidence = min(0.98, 0.35 + 0.45 * evidence_quality + 0.20 * agreement)
    else:
        freshness_score = 50
        confidence = 0.3

    return {
        "freshness_score": int(freshness_score),
        "evidence_quality": round(float(evidence_quality), 4),
        "verification_confidence": round(float(confidence), 4),
        "verification_confidence_label": "uncalibrated_heuristic",
        "components": {
            "truth_alignment": 1.0 if canonical_verdict == "SUPPORTED" else (0.5 if canonical_verdict in {"UNVERIFIABLE", "CONFLICTING"} else 0.0),
            "temporal_recency": round(recency, 4),
            "source_authority": round(authority, 4),
            "independent_agreement": round(agreement, 4),
            "evidence_completeness": round(completeness, 4),
        },
        "rationale": f"Verdict={canonical_verdict}, volatility={volatility_class}, quality={evidence_quality:.2f}, independent_agreement={agreement:.2f}.",
    }
