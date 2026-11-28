"""Intelligent 5-tier claim volatility classification and verification profile routing.

Combines semantic attribute/type signals, temporal cue markers, domain context, and policy overrides
without relying solely on naive keyword lists.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

from core.schemas_v2 import VolatilityClass


@dataclass(frozen=True)
class VolatilityProfile:
    volatility_class: VolatilityClass
    search_depth: str  # ultra-fast, fast, basic, advanced
    max_evidence_age_days: Optional[int]  # None => evergreen/historical accepted at any age
    verification_frequency_seconds: int
    cache_ttl_seconds: int
    search_budget: int
    historical_investigation_required: bool
    counter_evidence_required: bool
    default_topic: str  # general, news, finance


VOLATILITY_PROFILES: Dict[VolatilityClass, VolatilityProfile] = {
    "static": VolatilityProfile(
        volatility_class="static",
        search_depth="basic",
        max_evidence_age_days=None,
        verification_frequency_seconds=30 * 86400,
        cache_ttl_seconds=7 * 86400,
        search_budget=2,
        historical_investigation_required=False,
        counter_evidence_required=False,
        default_topic="general",
    ),
    "slowly_changing": VolatilityProfile(
        volatility_class="slowly_changing",
        search_depth="basic",
        max_evidence_age_days=365,
        verification_frequency_seconds=7 * 86400,
        cache_ttl_seconds=24 * 3600,
        search_budget=3,
        historical_investigation_required=True,
        counter_evidence_required=True,
        default_topic="general",
    ),
    "moderately_volatile": VolatilityProfile(
        volatility_class="moderately_volatile",
        search_depth="advanced",
        max_evidence_age_days=90,
        verification_frequency_seconds=24 * 3600,
        cache_ttl_seconds=6 * 3600,
        search_budget=4,
        historical_investigation_required=True,
        counter_evidence_required=True,
        default_topic="general",
    ),
    "highly_volatile": VolatilityProfile(
        volatility_class="highly_volatile",
        search_depth="advanced",
        max_evidence_age_days=30,
        verification_frequency_seconds=6 * 3600,
        cache_ttl_seconds=1800,
        search_budget=5,
        historical_investigation_required=True,
        counter_evidence_required=True,
        default_topic="general",
    ),
    "real_time": VolatilityProfile(
        volatility_class="real_time",
        search_depth="advanced",
        max_evidence_age_days=2,
        verification_frequency_seconds=900,
        cache_ttl_seconds=120,
        search_budget=5,
        historical_investigation_required=True,
        counter_evidence_required=True,
        default_topic="finance",
    ),
}

_PAST_EVENT_RE = re.compile(
    r"(?i)\b(was\s+(?:founded|established|born|signed|enacted|released|acquired)\s+in|in\s+1\d{3}|in\s+20[01]\d|historical(?:ly)?|originally\s+(?:released|cost|founded))\b"
)
_MATH_SCIENCE_RE = re.compile(
    r"(?i)\b(speed\s+of\s+light|boiling\s+point|atomic\s+number|pi\s+(?:equals|is)|theorem|pythagorean|sum\s+of\s+angles|prime\s+number|chemical\s+symbol|avogadro|gravitational\s+constant)\b"
)
_REAL_TIME_RE = re.compile(
    r"(?i)\b(stock\s+price|share\s+price|exchange\s+rate|spot\s+price|bitcoin\s+price|btc\s+price|eth\s+price|market\s+cap|current\s+weather|temperature\s+(?:right\s+now|today)|live\s+score|interest\s+rate\s+today|status\s+page\s+outage)\b"
)
_HIGHLY_VOLATILE_RE = re.compile(
    r"(?i)\b(latest\s+release|current\s+stable|latest\s+version|pricing|price|cost|costs|per\s+month|per\s+year|/mo|/month|/1m\s+tokens|ceo|chief\s+executive|president|prime\s+minister|deprecated|end[\s-]of[\s-]life|eol|discontinued|shut\s+down|available\s+in)\b"
)
_MODERATE_RE = re.compile(
    r"(?i)\b(supports\s+python|compatibility|sdk\s+supports|limit|quota|rate\s+limit|regulation|compliance|gdpr|hipaa|tax\s+rate|board\s+member|cfo|cto|office\s+location)\b"
)
_SLOWLY_RE = re.compile(
    r"(?i)\b(headquarters|founded|parent\s+company|subsidiary|specification|architecture|protocol|standard|rfc|license|max\s+context\s+window)\b"
)


def classify_volatility(
    *,
    claim_text: str,
    claim_type: str = "general",
    attribute: Optional[str] = None,
    temporal_refs: Optional[list[str]] = None,
    domain_override: Optional[str] = None,
    policy_override: Optional[Dict[str, Any]] = None,
) -> VolatilityClass:
    """Determine 5-tier volatility class from attribute semantics, temporal cues, category, and policy overrides."""
    # Explicit policy or domain override always wins when valid
    if policy_override:
        ov = policy_override.get("volatility_override")
        if not ov and isinstance(policy_override.get("volatility_overrides"), dict):
            ov = policy_override["volatility_overrides"].get(claim_type) or policy_override["volatility_overrides"].get(attribute or "")
        if ov in VOLATILITY_PROFILES:
            return ov  # type: ignore[return-value]
    if domain_override in VOLATILITY_PROFILES:
        return domain_override  # type: ignore[return-value]

    text = (claim_text or "").strip()
    attr = (attribute or "").strip().lower()
    ctype = (claim_type or "general").strip().lower()

    # Anchored closed historical facts or universal physical/mathematical truths are static
    if _MATH_SCIENCE_RE.search(text) or ctype in {"mathematical", "historical_fact", "science_constant"}:
        return "static"
    if _PAST_EVENT_RE.search(text) and not re.search(r"(?i)\b(currently|still|now|today|latest)\b", text):
        return "static"

    if _REAL_TIME_RE.search(text) or attr in {"stock_price", "exchange_rate", "live_status", "spot_price"}:
        return "real_time"

    if (
        attr in {"price", "monthly_price", "annual_price", "api_pricing", "latest_version", "current_release", "ceo", "head_of_state", "availability", "status", "support_status"}
        or ctype in {"pricing", "version", "leadership", "availability", "discontinuation"}
        or _HIGHLY_VOLATILE_RE.search(text)
    ):
        return "highly_volatile"

    if ctype in {"law", "regulation", "spec", "compatibility"} or attr in {"supported_versions", "regulation", "leadership_exec", "limit"} or _MODERATE_RE.search(text):
        return "moderately_volatile"

    if attr in {"headquarters", "founding_date", "license", "protocol"} or _SLOWLY_RE.search(text):
        return "slowly_changing"

    if temporal_refs and any(re.search(r"(?i)\b(currently|today|now|as of 202[5-9])\b", r) for r in temporal_refs):
        return "highly_volatile"

    return "moderately_volatile"


def get_volatility_profile(
    volatility_class: VolatilityClass,
    *,
    policy_override: Optional[Dict[str, Any]] = None,
) -> VolatilityProfile:
    base = VOLATILITY_PROFILES.get(volatility_class, VOLATILITY_PROFILES["moderately_volatile"])
    if not policy_override:
        return base
    cache_ttl_val = base.cache_ttl_seconds
    raw_ttl = policy_override.get("cache_ttl_seconds")
    if isinstance(raw_ttl, (int, float)):
        cache_ttl_val = int(raw_ttl)
    elif isinstance(raw_ttl, dict):
        matched = raw_ttl.get(volatility_class)
        if matched is not None:
            cache_ttl_val = int(matched)
    return VolatilityProfile(
        volatility_class=base.volatility_class,
        search_depth=str(policy_override.get("search_depth") or base.search_depth),
        max_evidence_age_days=policy_override.get("max_evidence_age_days", base.max_evidence_age_days),
        verification_frequency_seconds=int(policy_override.get("verification_frequency_seconds") or base.verification_frequency_seconds),
        cache_ttl_seconds=cache_ttl_val,
        search_budget=int(policy_override.get("max_search_budget") or base.search_budget),
        historical_investigation_required=bool(
            policy_override.get("require_historical_correctness", base.historical_investigation_required)
        ),
        counter_evidence_required=bool(policy_override.get("counter_evidence_required", base.counter_evidence_required)),
        default_topic=base.default_topic,
    )
