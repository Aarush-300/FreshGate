"""Atomic claim decomposition, structured field normalization, non-verifiable classification, and recovery.

Ensures compound statements such as:
"Product X costs $20 monthly and supports Python 3.10."
are split into independent atomic claims while preserving entity ownership, billing intervals,
locations, jurisdictions, product versions, temporal anchors, volatility class, and priority.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.schemas_v2 import VerifiabilityStatus, VolatilityClass
from core.value_normalizer import extract_billing_period, parse_typed_value
from core.volatility import classify_volatility


NON_VERIFIABLE_PATTERNS: Tuple[Tuple[re.Pattern[str], VerifiabilityStatus], ...] = (
    (re.compile(r"(?i)\b(i\s+think|in\s+my\s+(?:opinion|view)|arguably|probably\s+the\s+best|best\s+(?:choice|tool|framework)|should\s+probably|imo\b|personally\s+(?:believe|think|prefer)|looks?\s+(?:much\s+)?(?:better|worse)\s+than|my\s+favorite)\b"), "opinion"),
    (re.compile(r"(?i)\b(will\s+likely|is\s+expected\s+to|could\s+reach|might\s+become|predicted\s+to|forecast\s+to|by\s+203\d|in\s+the\s+future)\b"), "prediction"),
    (re.compile(r"(?i)\b(what\s+if|suppose\s+(?:that\b|[A-Z])|imagine\s+(?:if|how|what|that)\b|hypothetically|if\s+it\s+were|would\s+have\s+been)\b"), "hypothetical"),
    (re.compile(r"(?i)\b(once\s+upon\s+a\s+time|metaphor|poem|fictional\s+story|let's\s+write\s+a\s+story)\b"), "creative"),
    (re.compile(r"(?i)\b(delightful|intuitive|elegant|ugly|boring|exciting|amazing|terrible|feels?\s+faster)\b"), "subjective"),
)

TEMPORAL_REF_RE = re.compile(
    r"(?i)\b(?:currently|now|today|presently|as\s+of\s+(?:20\d{2}(?:-\d{2}(?:-\d{2})?)?|[A-Z][a-z]+\s+\d{1,2},?\s+20\d{2}|[A-Z][a-z]+\s+20\d{2})|since\s+(?:19|20)\d{2}|until\s+(?:19|20)\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+20\d{2}|in\s+(?:19|20)\d{2}|20\d{2}-\d{2}-\d{2}|monthly|annually|per\s+month|per\s+year)\b"
)

LOCATION_RE = re.compile(r"(?i)\bin\s+(India|United States|USA|US|EU|European Union|UK|United Kingdom|Canada|Australia|Singapore|Germany|Japan|France|California|New York|Texas)\b")
JURISDICTION_RE = re.compile(r"(?i)\b(GDPR|CCPA|HIPAA|SEC|FTC|FDA|EU|European Union|U\.S\. Federal|California|UK GDPR|RBI|SEBI)\b")
PRODUCT_VERSION_RE = re.compile(r"(?i)\b(v?\d+\.\d+(?:\.\d+)?(?:-(?:alpha|beta|rc\d*|lts))?|GPT-\d+(?:\.\d+)?[a-z\-]*|Claude\s+\d+(?:\.\d+)?|Gemini\s+\d+(?:\.\d+)?)\b")
COMPOUND_AND_VERB_RE = re.compile(
    r"\s+(?:and|while|but)\s+(?=(?:supports?|costs?|charges?|offers?|is|are|was|were|has|have|runs?|provides?|includes?|now|currently|requires?)\b)",
    re.IGNORECASE,
)


class AtomicClaimSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = "c1"
    text: str
    normalized_text: Optional[str] = None
    type: str = "general"
    entities: List[str] = Field(default_factory=list)
    entity: Optional[str] = None
    attribute: Optional[str] = None
    claimed_value: Optional[Any] = None
    unit: Optional[str] = None
    location: Optional[str] = None
    jurisdiction: Optional[str] = None
    product_version: Optional[str] = None
    explicit_temporal_refs: List[str] = Field(default_factory=list)
    temporal_anchor: Optional[str] = None
    numerical_value: Optional[str] = None
    answer_generated_at: Optional[str] = None
    volatility_class: VolatilityClass = "moderately_volatile"
    dependencies: List[str] = Field(default_factory=list)
    verification_priority: int = 50
    verifiability_status: VerifiabilityStatus = "factual"
    extraction_confidence: float = 0.8


def classify_verifiability(text: str) -> VerifiabilityStatus:
    clean = (text or "").strip()
    if not clean:
        return "non_verifiable"
    for pattern, status in NON_VERIFIABLE_PATTERNS:
        if pattern.search(clean):
            # If the sentence ALSO states an objective measurable price/version/date, let factual win
            if re.search(r"(\$\d+|₹\d+|€\d+|£\d+|v?\d+\.\d+\.\d+)", clean):
                continue
            return status
    return "factual"


def infer_entity_and_attribute(text: str, claim_type: str = "general", entities: Optional[List[str]] = None) -> Tuple[Optional[str], str]:
    clean = (text or "").strip()
    entity = entities[0] if entities else None
    if not entity:
        # Subject heuristic up to copula or action verb
        m = re.match(
            r"^\s*(?:Therefore,?\s+|Consequently,?\s+|Thus,?\s+|Hence,?\s+)?([A-Z][A-Za-z0-9\.\-_]+(?:\s+[A-Z0-9][A-Za-z0-9\.\-_]+){0,3})\s+(?:is|are|was|were|costs?|charges?|offers?|supports?|owns?|has|now|currently)\b",
            clean,
        )
        if m:
            entity = m.group(1).strip(" ,.")

    lower = clean.lower()
    if re.search(r"(\$|€|£|₹|\busd\b|\beur\b|\binr\b|\bcost|\bprice|\bpricing|\bfee\b)", lower):
        if "month" in lower or "/mo" in lower:
            attr = "monthly_price"
        elif "year" in lower or "annual" in lower or "/yr" in lower:
            attr = "annual_price"
        elif "token" in lower:
            attr = "api_pricing"
        else:
            attr = "price"
    elif re.search(r"(supports?\s+(?:python|node|java|go|rust|windows|linux|macos)|\bcompatibility\b)", lower):
        attr = "compatibility"
    elif re.search(r"(\blatest\b|\bcurrent\s+(?:stable\s+)?(?:release|version)\b|\bversion\b)", lower):
        attr = "latest_version"
    elif re.search(r"(\bceo\b|\bchief\s+executive\b|\bpresident\b|\bprime\s+minister\b|\bfounder\b)", lower):
        attr = "leadership"
    elif re.search(r"(\bavailable\s+in\b|\boffers\b.+\bin\b|\blaunched\s+in\b)", lower):
        attr = "availability"
    elif re.search(r"(\bowns\b|\bacquired\b|\bsubsidiary\b)", lower):
        attr = "ownership"
    elif re.search(r"(\bdeprecated\b|\bend[\s-]of[\s-]life\b|\beol\b|\bdiscontinued\b|\bshut\s+down\b)", lower):
        attr = "support_status"
    elif claim_type and claim_type != "general":
        attr = claim_type
    else:
        attr = "factual_statement"
    return entity, attr


def decompose_compound_clause(text: str) -> List[str]:
    """Split conjunctive multi-fact predicates while re-attaching the subject noun phrase to dangling predicates."""
    clean = (text or "").strip()
    if not clean:
        return []
    # Split on clear sentence boundaries first if multiple sentences passed together
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"])", clean) if s.strip()]
    atomic_clauses: List[str] = []
    for sent in parts:
        subclauses = [c.strip(" ,;") for c in COMPOUND_AND_VERB_RE.split(sent) if c.strip(" ,;")]
        if len(subclauses) <= 1:
            atomic_clauses.append(sent)
            continue
        # Extract leading subject from first clause so dangling second clause keeps product/entity identity
        subj_match = re.match(
            r"^\s*(?:The\s+)?([A-Z][A-Za-z0-9\.\-_]*(?:\s+[A-Z0-9][A-Za-z0-9\.\-_]*){0,3})\s+(?:is|are|was|were|costs?|charges?|offers?|supports?|owns?|has|runs?|provides?|includes?)\b",
            subclauses[0],
        )
        subject = subj_match.group(1) if subj_match else None
        for idx, sub in enumerate(subclauses):
            clause = sub if sub.endswith((".", "!", "?")) else f"{sub}."
            if idx > 0 and subject and not clause.lower().startswith(subject.lower()):
                if re.match(r"^(?:supports?|costs?|charges?|offers?|is|are|was|were|has|have|runs?|provides?|includes?|now|currently|requires?)\b", clause, re.IGNORECASE):
                    clause = f"{subject} {clause}"
            atomic_clauses.append(clause)
    return atomic_clauses


def enrich_atomic_claim(
    raw_claim: Dict[str, Any],
    *,
    generated_at: Optional[str] = None,
    policy_override: Optional[Dict[str, Any]] = None,
) -> AtomicClaimSchema:
    """Validate and enrich a raw extracted claim dictionary into a structured FreshGate 2.0 AtomicClaimSchema."""
    text = str(raw_claim.get("text") or "").strip()
    entities = [str(e).strip() for e in (raw_claim.get("entities") or []) if str(e).strip()]
    ctype = str(raw_claim.get("type") or "general").strip().lower()
    verifiability = raw_claim.get("verifiability_status") or classify_verifiability(text)
    if ctype in {"opinion", "prediction", "hypothetical", "creative", "subjective", "non_verifiable"}:
        verifiability = ctype  # type: ignore[assignment]

    entity = raw_claim.get("entity")
    attr = raw_claim.get("attribute")
    inferred_entity, inferred_attr = infer_entity_and_attribute(text, ctype, entities)
    entity = str(entity).strip() if entity else inferred_entity
    attr = str(attr).strip() if attr else inferred_attr
    if entity and entity not in entities:
        entities = [entity] + entities

    # Temporal references
    t_refs = list(raw_claim.get("explicit_temporal_refs") or [])
    for m in TEMPORAL_REF_RE.findall(text):
        val = m.strip()
        if val and val not in t_refs:
            t_refs.append(val)
    temporal_anchor = raw_claim.get("temporal_anchor") or (t_refs[0] if t_refs else None)

    # Location, jurisdiction, product version
    loc = raw_claim.get("location")
    if not loc:
        lm = LOCATION_RE.search(text)
        loc = lm.group(1) if lm else None
    jur = raw_claim.get("jurisdiction")
    if not jur:
        jm = JURISDICTION_RE.search(text)
        jur = jm.group(1) if jm else None
    pver = raw_claim.get("product_version")
    if not pver:
        vm = PRODUCT_VERSION_RE.search(text)
        pver = vm.group(1) if vm else None

    # Value & unit normalization
    claimed_val = raw_claim.get("claimed_value") or raw_claim.get("numerical_value")
    unit = raw_claim.get("unit")
    if claimed_val is None:
        m_val = re.search(r"((?:US\$|A\$|C\$|S\$|\$|€|£|₹)\s*[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion))?|v?\d+\.\d+(?:\.\d+)?|\d+(?:\.\d+)?%)", text, re.IGNORECASE)
        if m_val:
            claimed_val = m_val.group(1).strip()
    if not unit and claimed_val is not None:
        parsed = parse_typed_value(str(claimed_val), text)
        unit = parsed.per_unit or parsed.period or parsed.currency
    elif not unit:
        unit = extract_billing_period(text)

    volatility = raw_claim.get("volatility_class")
    if volatility not in {"static", "slowly_changing", "moderately_volatile", "highly_volatile", "real_time"}:
        volatility = classify_volatility(
            claim_text=text,
            claim_type=ctype,
            attribute=attr,
            temporal_refs=t_refs,
            policy_override=policy_override,
        )

    priority_map = {
        "real_time": 95,
        "highly_volatile": 85,
        "moderately_volatile": 65,
        "slowly_changing": 40,
        "static": 20,
    }
    priority = int(raw_claim.get("verification_priority") or (10 if verifiability != "factual" else priority_map.get(volatility, 50)))

    normalized_text = str(raw_claim.get("normalized_text") or "").strip()
    if not normalized_text:
        normalized_text = re.sub(r"\s+", " ", text).strip()

    try:
        return AtomicClaimSchema(
            id=str(raw_claim.get("id") or "c1"),
            text=text,
            normalized_text=normalized_text,
            type=ctype,
            entities=entities,
            entity=entity,
            attribute=attr,
            claimed_value=claimed_val,
            unit=unit,
            location=loc,
            jurisdiction=jur,
            product_version=pver,
            explicit_temporal_refs=t_refs,
            temporal_anchor=temporal_anchor,
            numerical_value=str(claimed_val) if claimed_val is not None else raw_claim.get("numerical_value"),
            answer_generated_at=generated_at or raw_claim.get("answer_generated_at"),
            volatility_class=volatility,
            dependencies=list(raw_claim.get("dependencies") or []),
            verification_priority=priority,
            verifiability_status=verifiability,
            extraction_confidence=float(raw_claim.get("extraction_confidence") or 0.8),
        )
    except ValidationError:
        return AtomicClaimSchema(
            id=str(raw_claim.get("id") or "c1"),
            text=text,
            normalized_text=normalized_text,
            type=ctype or "general",
            volatility_class=volatility,
            verifiability_status=verifiability,
        )


def recover_malformed_claims_json(raw_response: str) -> List[Dict[str, Any]]:
    """Recover structured claim arrays from malformed, fenced, truncated, or markdown-wrapped LLM JSON."""
    text = (raw_response or "").strip()
    if not text:
        return []
    # Strip markdown fences
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.MULTILINE).strip()

    for candidate in (text,):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
            if isinstance(parsed, dict) and isinstance(parsed.get("claims"), list):
                return [item for item in parsed["claims"] if isinstance(item, dict)]
        except Exception:
            pass

    # Extract bracketed array span
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            pass

    # Recover individual valid JSON objects from truncated stream
    recovered: List[Dict[str, Any]] = []
    for match in re.finditer(r"\{[^{}]+\}", text):
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict) and obj.get("text"):
                recovered.append(obj)
        except Exception:
            continue
    return recovered
