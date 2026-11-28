from __future__ import annotations
from typing import Optional, List, Literal, Dict, Any
from pydantic import BaseModel, Field

Verdict = Literal["confirmed", "contradicted", "partially_supported", "unverifiable"]
ExtractionStatus = Literal["success", "partial", "failed", "no_claims_detected"]
PipelineStatus = Literal[
    "completed",
    "completed_with_warnings",
    "no_claims_detected",
    "extraction_failed",
    "verification_failed",
    "partially_verified",
]


class Source(BaseModel):
    url: str
    domain: str = ""
    published: Optional[str] = None
    snippet: str
    authority_score: float = 0.5
    is_primary: bool = False
    relevance_score: float = 0.5
    source_type: str = "web"  # "web" | "api" | "document" | "academic" | "government"


class Claim(BaseModel):
    id: str
    text: str
    source_sentence: Optional[int] = None  # One-based position in the submitted text when known.
    normalized_text: str = ""
    type: str  # e.g., pricing, version, law, leadership, cybersecurity, financial...
    entities: List[str] = Field(default_factory=list)
    temporal_anchor: Optional[str] = None
    numerical_value: Optional[str] = None
    extraction_confidence: float = 1.0
    extraction_method: str = "llm"  # llm, heuristic, hybrid

    verdict: Optional[str] = None  # confirmed, contradicted, partially_supported, unverifiable
    verification_method: Optional[str] = None  # llm_judge, deterministic_evidence_rule, heuristic_fallback, manual_review
    explanation: Optional[str] = None
    confidence: float = 1.0
    score: Optional[int] = None  # 0 to 100

    evidence: List[str] = Field(default_factory=list)
    sources: List[Source] = Field(default_factory=list)
    supporting_sources: List[Source] = Field(default_factory=list)
    contradicting_sources: List[Source] = Field(default_factory=list)

    cached: bool = False
    correction: Optional[str] = None
    verification_timestamp: Optional[str] = None
    verification_id: Optional[str] = None
    claim_fingerprint: Optional[str] = None

    # Phase 1: Temporal Freshness Scoring
    last_verified_at: Optional[str] = None          # ISO timestamp
    freshness_half_life_seconds: Optional[int] = None  # per claim type
    degradation_curve: str = "exponential"          # "linear" | "exponential" | "step"

    # Phase 3: Predictive Claim Decomposition
    volatility_score: float = 0.5           # 0.0-1.0, likelihood of future change
    evidence_gap: float = 0.5               # confidence in evidence coverage
    temporal_stability: Optional[str] = None # "high" | "medium" | "low"
    predicted_flip_probability: Optional[float] = None
    recommended_check_interval: Optional[int] = None  # seconds

    # FreshGate 2.0 structured claim & verification extensions (all additive)
    canonical_verdict: Optional[str] = None
    reason_code: Optional[str] = None
    rule_id: Optional[str] = None
    volatility_class: Optional[str] = None
    entity: Optional[str] = None
    attribute: Optional[str] = None
    claimed_value: Optional[Any] = None
    unit: Optional[str] = None
    location: Optional[str] = None
    jurisdiction: Optional[str] = None
    product_version: Optional[str] = None
    explicit_temporal_refs: List[str] = Field(default_factory=list)
    answer_generated_at: Optional[str] = None
    dependencies: List[str] = Field(default_factory=list)
    requires_review: bool = False
    review_reason: Optional[str] = None
    verification_priority: int = 50
    verification_mode: Optional[str] = None
    evidence_items: List[Dict[str, Any]] = Field(default_factory=list)
    validated_quotations: List[Dict[str, Any]] = Field(default_factory=list)
    temporal_state: Optional[Dict[str, Any]] = None
    temporal_events: List[Dict[str, Any]] = Field(default_factory=list)
    decision_trace: Optional[Dict[str, Any]] = None
    repair: Optional[Dict[str, Any]] = None
    evidence_quality: Optional[float] = None
    verification_confidence_label: str = "uncalibrated_heuristic"
    freshness_risk: Optional[Dict[str, Any]] = None
    freshness_breakdown: Optional[Dict[str, Any]] = None
    search_executions: List[Dict[str, Any]] = Field(default_factory=list)
    verifiability_status: Optional[str] = "factual"



class ExtractionResult(BaseModel):
    claims: List[Claim] = Field(default_factory=list)
    status: ExtractionStatus = "success"
    extraction_method: str = "llm"  # llm, heuristic, hybrid
    error: Optional[str] = None
    raw_response: Optional[str] = None
    total_extracted: int = 0
    valid_claims: int = 0
    dropped_claims: int = 0
    is_fallback: bool = False
    is_complete: bool = True

    def __len__(self) -> int:
        return len(self.claims)

    def __iter__(self):
        return iter(self.claims)

    def __getitem__(self, idx):
        return self.claims[idx]

    def __eq__(self, other):
        if isinstance(other, list):
            return self.claims == other
        return super().__eq__(other)


class Summary(BaseModel):
    total: int
    checked: int
    stale: int
    avg_score: Optional[int] = None
    status: PipelineStatus = "completed"
    message: Optional[str] = None
    extraction_status: Optional[ExtractionStatus] = None
    extraction_method: Optional[str] = None
    verification_method: Optional[str] = None
    provider_health: Optional[Dict[str, Any]] = None
    verdict_counts: Dict[str, int] = Field(default_factory=dict)
    canonical_verdict_counts: Dict[str, int] = Field(default_factory=dict)
    repaired_claims: int = 0
    verification_mode: Optional[str] = None
    engine_version: Optional[str] = "freshgate-2.0.0"
    api_calls: int = 0
    estimated_credits: float = 0.0


class VerificationResult(BaseModel):
    claims: List[Claim]
    summary: Summary
    status: PipelineStatus = "completed"
    error: Optional[str] = None
    provider_health: Optional[Dict[str, Any]] = None
    policy_evaluation: Optional[Dict[str, Any]] = None
    verification_id: Optional[str] = None
    answer_generated_at: Optional[str] = None
    verification_mode: Optional[str] = None
    repair_mode: Optional[str] = None
    corrected_answer: Optional[str] = None
    repair_records: List[Dict[str, Any]] = Field(default_factory=list)
    dependency_graph: Optional[Dict[str, Any]] = None
    temporal_timeline: List[Dict[str, Any]] = Field(default_factory=list)
    search_executions: List[Dict[str, Any]] = Field(default_factory=list)
    certificate: Optional[Dict[str, Any]] = None
    score_summary: Optional[Dict[str, Any]] = None
    freshness_risk_summary: Optional[Dict[str, Any]] = None
