"""FreshGate 2.0 shared schemas for claims, evidence, temporal reasoning, traces, repairs, and certificates.

Backward compatible with legacy FreshGate models while providing strict structured validation
for atomic claim extraction, immutable source revisions, quotation validation, Temporal Truth Graph,
deterministic verdict settlement, cost-aware routing, automatic repair, and answer certificates.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


ENGINE_VERSION = "freshgate-2.0.0"
RULE_VERSION = "rules-2.0.0"

CanonicalVerdict = Literal[
    "SUPPORTED",
    "STALE",
    "INCORRECT_AT_ORIGIN",
    "CONTRADICTED",
    "CONFLICTING",
    "UNVERIFIABLE",
    "NOT_APPLICABLE",
]

VolatilityClass = Literal[
    "static",
    "slowly_changing",
    "moderately_volatile",
    "highly_volatile",
    "real_time",
]

VerificationMode = Literal["fast", "standard", "deep", "adaptive"]

RepairMode = Literal[
    "detection_only",
    "suggest_corrections",
    "auto_repair",
    "block_unsupported",
    "human_review",
]

SourceTypeV2 = Literal[
    "primary_official",
    "primary_docs",
    "regulatory",
    "research_paper",
    "news_major",
    "press_wire",
    "secondary_analysis",
    "aggregator",
    "forum_community",
    "unknown",
]

QuoteValidationStatus = Literal[
    "exact_match",
    "normalized_match",
    "matched_in_snippet_only",
    "rejected_fabricated",
    "unvalidated_no_content",
]

EvidenceStance = Literal[
    "supports",
    "contradicts",
    "supersedes",
    "contextual",
    "unrelated",
    "invalid",
]

VerifiabilityStatus = Literal[
    "factual",
    "opinion",
    "prediction",
    "hypothetical",
    "creative",
    "subjective",
    "non_verifiable",
]


def utc_now_iso() -> str:
    """Return canonical ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_hash(payload: Any) -> str:
    """Compute deterministic SHA-256 hex digest of a JSON-serializable object."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def map_canonical_to_legacy_verdict(canonical_verdict: str) -> str:
    """Map FreshGate 2.0 internal verdict cleanly onto legacy FreshGate public verdict strings."""
    mapping = {
        "SUPPORTED": "confirmed",
        "STALE": "contradicted",
        "INCORRECT_AT_ORIGIN": "contradicted",
        "CONTRADICTED": "contradicted",
        "CONFLICTING": "partially_supported",
        "UNVERIFIABLE": "unverifiable",
        "NOT_APPLICABLE": "confirmed",
    }
    return mapping.get(canonical_verdict, "unverifiable")


class TemporalInterval(BaseModel):
    model_config = ConfigDict(extra="allow")

    start: Optional[str] = None
    end: Optional[str] = None
    granularity: str = "unknown"  # exact, day, month, year, range, unknown
    uncertain: bool = True


class QuotationOffset(BaseModel):
    model_config = ConfigDict(extra="allow")

    start: Optional[int] = None
    end: Optional[int] = None
    normalization: str = "none"
    revision_id: Optional[str] = None


class NormalizedEvidence(BaseModel):
    """Unified evidence item separating search metadata, immutable revision content, and interpretation."""

    model_config = ConfigDict(extra="allow")

    evidence_id: str
    claim_id: str
    original_url: str
    canonical_url: str
    title: Optional[str] = None
    domain: str
    publisher: Optional[str] = None
    source_type: SourceTypeV2 = "unknown"

    # Five distinct temporal clocks (never conflate!)
    published_at: Optional[str] = None
    updated_at: Optional[str] = None
    retrieved_at: str = Field(default_factory=utc_now_iso)
    effective_at: Optional[str] = None
    temporal_interval: TemporalInterval = Field(default_factory=TemporalInterval)

    quotation: Optional[str] = None
    quotation_offsets: Optional[QuotationOffset] = None
    quote_validation_status: QuoteValidationStatus = "unvalidated_no_content"
    matched_excerpt: Optional[str] = None

    source_revision_id: Optional[str] = None
    content_hash: Optional[str] = None
    snippet: Optional[str] = None

    stance: EvidenceStance = "contextual"
    authority_score: float = 0.0
    authority_tier: str = "unknown"  # primary, reputable_secondary, community, unknown
    is_primary: bool = False
    temporal_relevance: float = 0.5
    extraction_status: str = "metadata_only"  # extracted, raw_content, snippet_only, failed, metadata_only
    independence_group_id: Optional[str] = None
    evidence_quality: float = 0.0
    relevance_score: float = 0.0
    extracted_value: Optional[Any] = None
    rejection_reason: Optional[str] = None
    unknown_fields: List[str] = Field(default_factory=list)


class SourceRevisionRecord(BaseModel):
    """Content-addressable immutable source revision stored by SHA-256 hash."""

    model_config = ConfigDict(extra="allow")

    revision_id: str
    canonical_url: str
    original_url: str
    content_hash: str
    parent_revision_id: Optional[str] = None
    domain: str = ""
    title: Optional[str] = None
    content_text: str = ""
    content_length: int = 0
    extraction_method: str = "snippet_only"
    published_at: Optional[str] = None
    updated_at: Optional[str] = None
    retrieved_at: str = Field(default_factory=utc_now_iso)
    http_status: Optional[int] = None
    failed_reason: Optional[str] = None


class SearchExecutionRecord(BaseModel):
    """Per-request telemetry record for Tavily Search and Extract operations."""

    model_config = ConfigDict(extra="allow")

    execution_id: str
    session_id: Optional[str] = None
    claim_id: Optional[str] = None
    pass_name: str = "pass_1_discovery"
    query: str
    provider: str = "tavily_search"  # tavily_search, tavily_extract, fixture
    config: Dict[str, Any] = Field(default_factory=dict)
    duration_ms: float = 0.0
    result_count: int = 0
    failed_count: int = 0
    status: str = "ok"  # ok, cached, coalesced, timeout, rate_limited, error, budget_exhausted
    cache_status: str = "miss"  # hit, miss, coalesced, bypass
    estimated_credits: float = 0.0
    measured_credits: Optional[float] = None
    error: Optional[str] = None
    executed_at: str = Field(default_factory=utc_now_iso)


class ClaimDependencyEdge(BaseModel):
    """Directed edge in a multi-claim dependency graph."""

    model_config = ConfigDict(extra="allow")

    edge_id: str
    source_claim_id: str  # Prerequisite claim
    target_claim_id: str  # Dependent claim
    dependency_type: str = "premise"  # premise, ownership, derived_pricing, availability, temporal_anchor
    rationale: str = ""
    confidence: float = 0.7


class TemporalStateRecord(BaseModel):
    """Versioned factual state node in the Temporal Truth Graph."""

    model_config = ConfigDict(extra="allow")

    state_id: str
    entity: str
    attribute: str
    value_raw: str
    value_normalized: Optional[Dict[str, Any]] = None
    unit: Optional[str] = None
    location: Optional[str] = None
    jurisdiction: Optional[str] = None
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    boundary_uncertainty: bool = True
    supporting_revision_ids: List[str] = Field(default_factory=list)
    contradicting_revision_ids: List[str] = Field(default_factory=list)
    superseded_by_state_id: Optional[str] = None
    retrieved_at: str = Field(default_factory=utc_now_iso)
    confidence_note: str = "evidence_inferred"


class TemporalEventRecord(BaseModel):
    """Recorded transition event between two factual states."""

    model_config = ConfigDict(extra="allow")

    event_id: str
    entity: str
    attribute: str
    old_value: Optional[Any] = None
    new_value: Optional[Any] = None
    effective_date: Optional[str] = None
    effective_date_range: Optional[TemporalInterval] = None
    detected_at: str = Field(default_factory=utc_now_iso)
    evidence_revision_id: Optional[str] = None
    quotation: Optional[str] = None
    event_type: str = "value_change"


class AppliedRuleRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    rule_id: str
    rule_name: str
    matched: bool
    reason: str


class DecisionTraceRecord(BaseModel):
    """Structured machine-readable audit trace for a claim verdict (no hidden CoT)."""

    model_config = ConfigDict(extra="allow")

    trace_id: str
    claim_id: str
    normalized_claim: str
    volatility_class: VolatilityClass = "moderately_volatile"
    verification_mode: VerificationMode = "standard"
    queries_executed: List[Dict[str, Any]] = Field(default_factory=list)
    sources_considered: List[Dict[str, Any]] = Field(default_factory=list)
    sources_rejected: List[Dict[str, Any]] = Field(default_factory=list)
    rejection_reasons: List[str] = Field(default_factory=list)
    validated_quotations: List[Dict[str, Any]] = Field(default_factory=list)
    evidence_stances: Dict[str, int] = Field(default_factory=dict)
    temporal_events: List[Dict[str, Any]] = Field(default_factory=list)
    authority_assessments: List[Dict[str, Any]] = Field(default_factory=list)
    independence_groups: Dict[str, List[str]] = Field(default_factory=dict)
    applied_rules: List[AppliedRuleRecord] = Field(default_factory=list)
    evidence_sufficiency: Dict[str, Any] = Field(default_factory=dict)
    temporal_analysis: Dict[str, Any] = Field(default_factory=dict)
    final_canonical_verdict: CanonicalVerdict = "UNVERIFIABLE"
    legacy_verdict: str = "unverifiable"
    reason_code: str = "UNKNOWN"
    freshness_score: int = 50
    evidence_quality: float = 0.0
    verification_confidence: float = 0.0
    freshness_risk: float = 0.5
    applied_policy: Optional[Dict[str, Any]] = None
    engine_version: str = ENGINE_VERSION
    rule_version: str = RULE_VERSION
    created_at: str = Field(default_factory=utc_now_iso)


class RepairRecord(BaseModel):
    """Evidence-backed automatic correction record for a single claim."""

    model_config = ConfigDict(extra="allow")

    claim_id: str
    original_statement: str
    corrected_statement: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    effective_change_date: Optional[str] = None
    supporting_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    correction_status: Literal[
        "repaired",
        "suggested",
        "blocked",
        "human_review_required",
        "unresolved",
        "no_change_needed",
    ] = "unresolved"
    reverified: bool = False
    reverified_verdict: Optional[str] = None
    notes: Optional[str] = None


class AnswerCertificate(BaseModel):
    """SHA-256 content-addressable integrity receipt for a completed verification run.

    Note: A content hash guarantees integrity and provenance of the verification record;
    it is not a cryptographic digital signature unless an external signing key signs HMAC,
    and it does not certify infallible factual truth.
    """

    model_config = ConfigDict(extra="allow")

    certificate_id: str
    verification_id: str
    answer_hash: str
    verification_timestamp: str
    engine_version: str = ENGINE_VERSION
    rule_version: str = RULE_VERSION
    applied_policy: Optional[Dict[str, Any]] = None
    claim_verdicts: List[Dict[str, Any]] = Field(default_factory=list)
    evidence_references: List[Dict[str, Any]] = Field(default_factory=list)
    source_revision_hashes: List[str] = Field(default_factory=list)
    freshness_scores: Dict[str, Any] = Field(default_factory=dict)
    correction_status: str = "none"
    certificate_content_hash: str
    hmac_signature: Optional[str] = None
    signature_algorithm: str = "sha256-content-hash"
    integrity_statement: str = (
        "Establishes record integrity and provenance of the stored verification artifacts; "
        "a content hash is not a cryptographic signature unless signed with a key and does not prove factual truth."
    )
