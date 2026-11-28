"""Typed value and scope normalization/comparison engine for FreshGate 2.0.

Independently implements structured scope-before-amount normalization covering currencies,
units/denominators (monthly/annual/seat/1M tokens), versions, quantities, percentages, dates,
and multi-clause numeric comparisons to prevent entity/tier/billing traps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


CURRENCY_MAP = {
    "$": "USD_AMBIGUOUS",
    "US$": "USD",
    "USD": "USD",
    "A$": "AUD",
    "AUD": "AUD",
    "C$": "CAD",
    "CAD": "CAD",
    "S$": "SGD",
    "SGD": "SGD",
    "€": "EUR",
    "EUR": "EUR",
    "£": "GBP",
    "GBP": "GBP",
    "₹": "INR",
    "RS": "INR",
    "RS.": "INR",
    "INR": "INR",
    "¥": "JPY_CNY_AMBIGUOUS",
    "JPY": "JPY",
    "CNY": "CNY",
    "CHF": "CHF",
}

MULTIPLIER_MAP = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
    "t": 1e12,
    "trillion": 1e12,
}

BILLING_PERIOD_ALIASES = {
    "mo": "month",
    "mon": "month",
    "month": "month",
    "monthly": "month",
    "per month": "month",
    "/mo": "month",
    "/month": "month",
    "yr": "year",
    "year": "year",
    "yearly": "year",
    "annual": "year",
    "annually": "year",
    "per year": "year",
    "/yr": "year",
    "/year": "year",
    "day": "day",
    "daily": "day",
    "/day": "day",
    "week": "week",
    "weekly": "week",
    "/week": "week",
    "hour": "hour",
    "hourly": "hour",
    "/hr": "hour",
    "/hour": "hour",
}

CURRENCY_IN_TEXT_RE = re.compile(
    r"(?i)\b(usd|eur|gbp|inr|aud|cad|sgd|jpy|cny|chf)\b|(?<![A-Za-z])(US\$|A\$|C\$|S\$|\$|€|£|₹|¥)"
)
NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*(thousand|million|billion|trillion|mn|bn|k|m|b|t|%)?",
    re.IGNORECASE,
)
VERSION_RE = re.compile(r"\bv?(\d+)\.(\d+)(?:\.(\d+))?(?:[-.]?(alpha|beta|rc\d*|lts))?\b", re.IGNORECASE)
PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent|pct\b)", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
BILLING_RE = re.compile(r"(?i)(/mo\b|/month\b|/yr\b|/year\b|/day\b|/hr\b|/hour\b|\bper\s+(?:month|year|day|hour|seat|user|1m\s+tokens)\b|\b(?:monthly|annual|annually|yearly)\b)")
TOKEN_UNIT_RE = re.compile(r"(?i)(?:per\s+|/)(\d+\s*[km]?\s*tokens?|seat|user|request|call|gb|tb|mb)")


@dataclass
class NormalizedValue:
    kind: str  # money, version, percent, date, quantity, boolean, string
    raw: str
    numeric: Optional[float] = None
    currency: Optional[str] = None
    currency_ambiguous: bool = False
    period: Optional[str] = None
    per_unit: Optional[str] = None
    version_tuple: Optional[Tuple[int, ...]] = None
    version_qualifier: Optional[str] = None
    normalized_text: str = ""
    scope_tokens: List[str] = field(default_factory=list)


@dataclass
class ValueComparisonResult:
    status: str  # match, mismatch, scope_mismatch, currency_ambiguous, uncomparable
    reason: str
    claim_value: NormalizedValue
    evidence_value: NormalizedValue


def normalize_currency_code(token: Optional[str], context_text: str = "") -> Tuple[Optional[str], bool]:
    if not token:
        return None, False
    up = token.strip().upper()
    mapped = CURRENCY_MAP.get(up, CURRENCY_MAP.get(token.strip()))
    if not mapped:
        return None, False
    if mapped == "USD_AMBIGUOUS":
        ctx = context_text.lower()
        for explicit in ("aud", "australian", "cad", "canadian", "sgd", "singapore", "hkd"):
            if explicit in ctx:
                return explicit[:3].upper(), False
        if "usd" in ctx or "us$" in ctx or "u.s." in ctx:
            return "USD", False
        return "USD", True
    if mapped == "JPY_CNY_AMBIGUOUS":
        ctx = context_text.lower()
        if "cny" in ctx or "rmb" in ctx or "yuan" in ctx:
            return "CNY", False
        return "JPY", True
    return mapped, False


def extract_billing_period(text: str) -> Optional[str]:
    lower = (text or "").lower()
    for pat, canonical in BILLING_PERIOD_ALIASES.items():
        if re.search(rf"(?<!\w){re.escape(pat)}(?!\w)", lower):
            return canonical
    return None


def parse_typed_value(raw: str, context: str = "") -> NormalizedValue:
    text = (raw or "").strip()
    combined = f"{text} {context}".strip()

    # Percent check before money/quantity
    pm = PERCENT_RE.search(text)
    if pm:
        val = float(pm.group(1))
        return NormalizedValue(kind="percent", raw=text, numeric=val, per_unit="%", normalized_text=f"{val}%")

    # Currency check
    cm = CURRENCY_IN_TEXT_RE.search(text)
    if cm:
        sym = cm.group(1) or cm.group(2)
        currency, ambiguous = normalize_currency_code(sym, combined)
        nm = NUMBER_RE.search(text)
        num = None
        if nm:
            whole = nm.group(1).replace(",", "")
            frac = nm.group(2) or ""
            num = float(f"{whole}.{frac}" if frac else whole)
            mult = (nm.group(3) or "").lower()
            if mult in MULTIPLIER_MAP:
                num *= MULTIPLIER_MAP[mult]
        period = extract_billing_period(combined)
        tm = TOKEN_UNIT_RE.search(combined)
        per_unit = tm.group(1).lower().strip() if tm else None
        return NormalizedValue(
            kind="money",
            raw=text,
            numeric=num,
            currency=currency,
            currency_ambiguous=ambiguous,
            period=period,
            per_unit=per_unit,
            normalized_text=f"{currency or ''} {num if num is not None else text} {period or ''}".strip(),
        )

    # ISO Date check
    dm = ISO_DATE_RE.search(text)
    if dm:
        iso = f"{int(dm.group(1)):04d}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
        return NormalizedValue(kind="date", raw=text, normalized_text=iso)

    # Version check (must contain major.minor or explicit 'v' prefix so decimal currency/prices don't match accidentally)
    vm = VERSION_RE.search(text)
    if vm and ("." in text or text.lower().startswith("v")):
        major, minor = int(vm.group(1)), int(vm.group(2))
        patch = int(vm.group(3)) if vm.group(3) is not None else 0
        qual = vm.group(4).lower() if vm.group(4) else None
        has_patch = vm.group(3) is not None
        vtuple = (major, minor, patch) if has_patch else (major, minor)
        return NormalizedValue(
            kind="version",
            raw=text,
            version_tuple=vtuple,
            version_qualifier=qual,
            normalized_text=".".join(str(x) for x in vtuple) + (f"-{qual}" if qual else ""),
        )

    # Plain quantity
    nm = NUMBER_RE.search(text)
    if nm and len(text) <= 40:
        whole = nm.group(1).replace(",", "")
        frac = nm.group(2) or ""
        num = float(f"{whole}.{frac}" if frac else whole)
        mult = (nm.group(3) or "").lower()
        if mult in MULTIPLIER_MAP:
            num *= MULTIPLIER_MAP[mult]
        tm = TOKEN_UNIT_RE.search(combined)
        per_unit = tm.group(1).lower().strip() if tm else None
        return NormalizedValue(kind="quantity", raw=text, numeric=num, per_unit=per_unit, normalized_text=str(num))

    # Normalized string fallback
    clean = re.sub(r"\s+", " ", text.lower()).strip(" .,:;")
    return NormalizedValue(kind="string", raw=text, normalized_text=clean)


def compare_typed_values(
    claim_raw: str,
    evidence_raw: str,
    *,
    claim_context: str = "",
    evidence_context: str = "",
    claim_tier_or_scope: Optional[str] = None,
    evidence_tier_or_scope: Optional[str] = None,
    tolerance_ratio: float = 0.01,
) -> ValueComparisonResult:
    """Compare claimed value vs evidence value, checking scope/currency/period BEFORE numeric equality."""
    cv = parse_typed_value(claim_raw, claim_context)
    ev = parse_typed_value(evidence_raw, evidence_context)

    if claim_tier_or_scope and evidence_tier_or_scope:
        if claim_tier_or_scope.strip().lower() != evidence_tier_or_scope.strip().lower():
            return ValueComparisonResult(
                status="scope_mismatch",
                reason=f"Scope/tier mismatch: claim='{claim_tier_or_scope}' vs evidence='{evidence_tier_or_scope}'",
                claim_value=cv,
                evidence_value=ev,
            )

    if cv.kind != ev.kind:
        if {cv.kind, ev.kind} == {"money", "quantity"} and (cv.currency or ev.currency):
            pass
        else:
            return ValueComparisonResult(
                status="uncomparable",
                reason=f"Kind mismatch: {cv.kind} vs {ev.kind}",
                claim_value=cv,
                evidence_value=ev,
            )

    if cv.kind == "money":
        if cv.currency and ev.currency and cv.currency != ev.currency:
            return ValueComparisonResult(
                status="scope_mismatch",
                reason=f"Currency mismatch: {cv.currency} vs {ev.currency}",
                claim_value=cv,
                evidence_value=ev,
            )
        if cv.period and ev.period and cv.period != ev.period:
            return ValueComparisonResult(
                status="scope_mismatch",
                reason=f"Billing interval mismatch: {cv.period} vs {ev.period}",
                claim_value=cv,
                evidence_value=ev,
            )
        if cv.per_unit and ev.per_unit and cv.per_unit != ev.per_unit:
            return ValueComparisonResult(
                status="scope_mismatch",
                reason=f"Unit basis mismatch: {cv.per_unit} vs {ev.per_unit}",
                claim_value=cv,
                evidence_value=ev,
            )
        if cv.numeric is None or ev.numeric is None:
            return ValueComparisonResult("uncomparable", "Missing numeric value in price comparison", cv, ev)
        diff = abs(cv.numeric - ev.numeric)
        tol = max(abs(cv.numeric), abs(ev.numeric)) * tolerance_ratio
        if diff <= max(tol, 1e-9):
            return ValueComparisonResult("match", "Exact or within tolerance price match", cv, ev)
        return ValueComparisonResult("mismatch", f"Price differs: {cv.numeric} vs {ev.numeric}", cv, ev)

    if cv.kind == "version":
        if cv.version_tuple == ev.version_tuple and cv.version_qualifier == ev.version_qualifier:
            return ValueComparisonResult("match", "Exact version match", cv, ev)
        if cv.version_tuple and ev.version_tuple and len(cv.version_tuple) == 2 and len(ev.version_tuple) == 3:
            if cv.version_tuple == ev.version_tuple[:2] and ev.version_qualifier == cv.version_qualifier:
                return ValueComparisonResult("match", "Minor-series prefix matches patch release", cv, ev)
        return ValueComparisonResult(
            "mismatch",
            f"Version differs: {cv.normalized_text} vs {ev.normalized_text}",
            cv,
            ev,
        )

    if cv.kind in {"quantity", "percent"}:
        if cv.numeric is None or ev.numeric is None:
            return ValueComparisonResult("uncomparable", "Missing numeric quantity", cv, ev)
        diff = abs(cv.numeric - ev.numeric)
        tol = max(abs(cv.numeric), abs(ev.numeric)) * tolerance_ratio
        if diff <= max(tol, 1e-9):
            return ValueComparisonResult("match", "Quantity matches within tolerance", cv, ev)
        return ValueComparisonResult("mismatch", f"Numeric mismatch: {cv.numeric} vs {ev.numeric}", cv, ev)

    if cv.normalized_text == ev.normalized_text:
        return ValueComparisonResult("match", "Normalized string match", cv, ev)
    return ValueComparisonResult("mismatch", f"Value differs: '{cv.normalized_text}' vs '{ev.normalized_text}'", cv, ev)
