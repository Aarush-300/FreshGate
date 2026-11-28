"""Predictive Freshness Risk heuristic for prioritizing Watchtower re-verification.

Explicitly documented as an operational scheduling heuristic (not a calibrated statistical forecast).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.temporal import parse_flexible_datetime
from core.volatility import get_volatility_profile

UPCOMING_CHANGE_CUE_RE = re.compile(
    r"(?i)\b(will\s+increase|starting\s+(?:next|in)|scheduled\s+for|deprecation\s+notice|sunset(?:ting)?|end\s+of\s+life\s+on|effective\s+202[6-9]|upcoming\s+change|beta\s+period\s+ends)\b"
)

VOLATILITY_BASE_RISK = {
    "static": 0.05,
    "slowly_changing": 0.22,
    "moderately_volatile": 0.48,
    "highly_volatile": 0.76,
    "real_time": 0.94,
}


def assess_freshness_risk(
    *,
    volatility_class: str = "moderately_volatile",
    last_verified_at: Optional[str] = None,
    historical_change_count: int = 0,
    historical_observations: int = 0,
    evidence_items: Optional[List[Dict[str, Any]]] = None,
    canonical_verdict: str = "SUPPORTED",
    failed_extract_ratio: float = 0.0,
) -> Dict[str, Any]:
    """Compute operational freshness risk (0.0-1.0) and recommended Watchtower interval."""
    vclass = volatility_class if volatility_class in VOLATILITY_BASE_RISK else "moderately_volatile"
    profile = get_volatility_profile(vclass)  # type: ignore[arg-type]

    risk = VOLATILITY_BASE_RISK[vclass]
    factors: List[str] = [f"base_volatility:{vclass}={risk:.2f}"]

    # Adjust by elapsed verification time relative to recommended frequency
    if last_verified_at:
        parsed = parse_flexible_datetime(last_verified_at)
        if parsed:
            dt, _ = parsed
            elapsed_s = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
            ratio = min(1.5, elapsed_s / max(60.0, float(profile.verification_frequency_seconds)))
            age_boost = round(0.15 * ratio, 4)
            risk += age_boost
            if age_boost > 0.03:
                factors.append(f"elapsed_verification_window=+{age_boost:.2f}")

    # Historical change rate when at least 2 observations exist
    if historical_observations >= 2 and historical_change_count > 0:
        change_rate = min(1.0, historical_change_count / max(1, historical_observations))
        hist_boost = round(0.15 * change_rate, 4)
        risk += hist_boost
        factors.append(f"observed_change_history({historical_change_count}/{historical_observations})=+{hist_boost:.2f}")

    # Upcoming documented change cues in retrieved evidence
    evs = evidence_items or []
    upcoming_found = any(UPCOMING_CHANGE_CUE_RE.search(str(ev.get("quotation") or ev.get("snippet") or "")) for ev in evs)
    if upcoming_found:
        risk += 0.14
        factors.append("upcoming_change_cue_detected=+0.14")

    # Source availability degradation
    if failed_extract_ratio > 0.4:
        risk += 0.06
        factors.append("partial_source_unavailability=+0.06")

    if canonical_verdict in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED"}:
        risk = max(risk, 0.90)
        factors.append("already_non_supported=floor_0.90")
    elif canonical_verdict == "NOT_APPLICABLE":
        risk = 0.02
        factors = ["non_verifiable_claim=0.02"]

    risk = round(max(0.0, min(1.0, risk)), 4)

    if risk >= 0.80:
        band = "critical"
        next_interval = max(300, min(profile.verification_frequency_seconds, 1800))
    elif risk >= 0.60:
        band = "high"
        next_interval = max(1800, min(profile.verification_frequency_seconds, 6 * 3600))
    elif risk >= 0.30:
        band = "moderate"
        next_interval = profile.verification_frequency_seconds
    else:
        band = "low"
        next_interval = profile.verification_frequency_seconds

    return {
        "risk_score": risk,
        "risk_band": band,
        "recommended_interval_seconds": int(next_interval),
        "heuristic_label": "operational_scheduling_heuristic_uncalibrated",
        "factors": factors,
    }
