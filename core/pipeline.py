"""Centralized FreshGate 2.0 Verification Pipeline Orchestrator."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.atomic_claims import enrich_atomic_claim
from core.cache import ClaimCacheBase, SQLiteClaimCache, get_cache
from core.categories import category_registry
from core.certificates import generate_answer_certificate, generate_answer_certificate_dict
from core.dependency_graph import build_claim_dependency_graph, propagate_dependency_review
from core.extractor import ClaimExtractor
from core.history import record_claims
from core.metrics import metrics
from core.models import Claim, ExtractionResult, PipelineStatus, Summary, VerificationResult
from core.persistence import SQLiteFeatureStore
from core.policies import cached_result_is_eligible, evaluate_policy_result
from core.policy_models import PolicyConfig
from core.repair import repair_answer
from core.schemas_v2 import ENGINE_VERSION, RULE_VERSION, RepairMode, utc_now_iso
from core.scorer import calculate_score, compute_score_dimensions
from core.store_v2 import get_v2_store
from core.triage import triage_claims
from core.verifier import ClaimVerifier
from core.volatility import get_volatility_profile

logger = logging.getLogger(__name__)


def _policy_cache_key_suffix(
    policy: Optional[PolicyConfig],
    *,
    mode: str,
    generated_at: Optional[str],
) -> str:
    parts = [f"rules={RULE_VERSION}", f"mode={mode}", f"gen={generated_at or ''}"]
    if policy:
        parts.append(f"pol={policy.id}")
        parts.append(f"pref={','.join(sorted(policy.preferred_domains))}")
        parts.append(f"allow={','.join(sorted(policy.allowed_domains))}")
        parts.append(f"block={','.join(sorted(policy.blocked_domains))}")
        parts.append(f"minsrc={policy.minimum_source_count}")
        parts.append(f"vm={policy.verification_mode}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


class FreshGatePipeline:
    """End-to-end FreshGate 2.0 verification pipeline with deterministic settlement, repair, dependencies, and certificates."""

    def __init__(
        self,
        extractor: Optional[ClaimExtractor] = None,
        verifier: Optional[ClaimVerifier] = None,
        cache: Optional[ClaimCacheBase] = None,
        history_store: Optional[SQLiteFeatureStore] = None,
        v2_store: Optional[Any] = None,
    ):
        self.extractor = extractor or ClaimExtractor()
        self.verifier = verifier or ClaimVerifier()
        self.cache = cache if cache is not None else get_cache()
        self.history_store = history_store
        self.v2_store = v2_store

    async def verify(
        self,
        answer_text: str,
        single_flight_scope: Optional[str] = None,
        policy: Optional[PolicyConfig] = None,
        owner_id: Optional[str] = None,
        *,
        generated_at: Optional[str] = None,
        mode: Optional[str] = None,
        repair_mode: Optional[RepairMode] = None,
        bypass_cache: bool = False,
        latency_budget_ms: Optional[int] = None,
        document: bool = False,
        use_cache: bool = True,
    ) -> VerificationResult:
        """Execute full FreshGate 2.0 verification pipeline on an AI answer."""
        verification_started = time.perf_counter()
        verification_id = f"ver-{uuid.uuid4().hex[:16]}"
        session_id = f"ses-{uuid.uuid4().hex[:16]}"
        verification_mode = (mode or "standard").strip().lower()
        effective_repair_mode: RepairMode = (
            repair_mode
            or (getattr(policy, "repair_mode", None) if policy else None)
            or ("auto_repair" if (policy and getattr(policy, "allow_auto_repair", False)) else "suggest_corrections")
        )  # type: ignore[assignment]
        policy_dict = policy.model_dump() if policy else None
        if self.v2_store is not None:
            v2_store = self.v2_store
        elif isinstance(self.history_store, SQLiteFeatureStore):
            v2_store = get_v2_store(db_path=self.history_store.db_path)
        else:
            cache_db = getattr(self.cache, "db_path", None)
            if isinstance(cache_db, str) and cache_db and cache_db != ":memory:" and "freshgate_cache.db" not in cache_db:
                v2_store = get_v2_store(db_path=cache_db + ".v2.db")
            else:
                v2_store = get_v2_store()

        if not answer_text or not answer_text.strip():
            return VerificationResult(
                claims=[],
                summary=Summary(
                    total=0,
                    checked=0,
                    stale=0,
                    avg_score=None,
                    status="no_claims_detected",
                    message="No input text provided.",
                    extraction_status="no_claims_detected",
                    verification_mode=verification_mode,
                    engine_version=ENGINE_VERSION,
                ),
                status="no_claims_detected",
                verification_id=verification_id,
                answer_generated_at=generated_at,
                verification_mode=verification_mode,
                repair_mode=effective_repair_mode,
            )

        # Step 1: Extract atomic factual claims
        extraction_res: ExtractionResult
        try:
            try:
                extract = getattr(self.extractor, "extract_document", self.extractor.extract) if document else self.extractor.extract
                raw_ext = await extract(
                    answer_text,
                    generated_at=generated_at,
                    policy_override=policy_dict,
                )
            except TypeError:
                raw_ext = await self.extractor.extract(answer_text)
            if isinstance(raw_ext, list):
                extraction_res = ExtractionResult(
                    claims=raw_ext,
                    status="success" if raw_ext else "no_claims_detected",
                    total_extracted=len(raw_ext),
                    valid_claims=len(raw_ext),
                )
            else:
                extraction_res = raw_ext
        except Exception as e:
            logger.error("ClaimExtractor threw unhandled exception: %s", e)
            extraction_res = ExtractionResult(claims=[], status="failed", error=str(e))

        openai_status = "configured"
        try:
            from core.llm_manager import get_llm_manager
            openai_status = get_llm_manager().stats.status
        except Exception:
            openai_status = "unknown"

        tavily_status = getattr(self.verifier.tavily_client, "status", "configured")
        provider_health = {"openai": openai_status, "tavily": tavily_status}

        if extraction_res.status == "failed":
            return VerificationResult(
                claims=[],
                summary=Summary(
                    total=0,
                    checked=0,
                    stale=0,
                    avg_score=None,
                    status="extraction_failed",
                    message=f"Claim extraction failed: {extraction_res.error}",
                    extraction_status="failed",
                    extraction_method=extraction_res.extraction_method,
                    provider_health=provider_health,
                    verification_mode=verification_mode,
                    engine_version=ENGINE_VERSION,
                ),
                status="extraction_failed",
                error=extraction_res.error,
                provider_health=provider_health,
                verification_id=verification_id,
                answer_generated_at=generated_at,
                verification_mode=verification_mode,
                repair_mode=effective_repair_mode,
            )

        if extraction_res.status == "no_claims_detected":
            return VerificationResult(
                claims=[],
                summary=Summary(
                    total=0,
                    checked=0,
                    stale=0,
                    avg_score=100,
                    status="no_claims_detected",
                    message="No volatile factual claims found. Response passed through as stable.",
                    extraction_status="no_claims_detected",
                    extraction_method=extraction_res.extraction_method,
                    provider_health=provider_health,
                    verification_mode=verification_mode,
                    engine_version=ENGINE_VERSION,
                ),
                status="no_claims_detected",
                provider_health=provider_health,
                verification_id=verification_id,
                answer_generated_at=generated_at,
                verification_mode=verification_mode,
                repair_mode=effective_repair_mode,
            )

        if not extraction_res.claims:
            return VerificationResult(
                claims=[],
                summary=Summary(
                    total=0,
                    checked=0,
                    stale=0,
                    avg_score=None,
                    status="completed_with_warnings",
                    message="No claims were extracted from the input text.",
                    extraction_status=extraction_res.status,
                    extraction_method=extraction_res.extraction_method,
                    provider_health=provider_health,
                    verification_mode=verification_mode,
                    engine_version=ENGINE_VERSION,
                ),
                status="completed_with_warnings",
                provider_health=provider_health,
                verification_id=verification_id,
                answer_generated_at=generated_at,
                verification_mode=verification_mode,
                repair_mode=effective_repair_mode,
            )

        all_claims = extraction_res.claims
        # Enrich atomic fields if custom/mock extractor omitted them
        for c in all_claims:
            if c.volatility_class is None or c.entity is None or c.attribute is None:
                enr = enrich_atomic_claim(c.model_dump(), generated_at=generated_at, policy_override=policy_dict)
                c.entity = c.entity or enr.entity
                c.attribute = c.attribute or enr.attribute
                c.claimed_value = c.claimed_value if c.claimed_value is not None else enr.claimed_value
                c.unit = c.unit or enr.unit
                c.location = c.location or enr.location
                c.jurisdiction = c.jurisdiction or enr.jurisdiction
                c.product_version = c.product_version or enr.product_version
                c.explicit_temporal_refs = c.explicit_temporal_refs or enr.explicit_temporal_refs
                c.answer_generated_at = generated_at or c.answer_generated_at
                c.volatility_class = c.volatility_class or enr.volatility_class
                c.verifiability_status = (
                    enr.verifiability_status
                    if enr.verifiability_status != "factual"
                    else (c.verifiability_status or "factual")
                )
                c.verification_priority = enr.verification_priority

        total_extracted = len(all_claims)
        metrics.inc_claims_extracted(total_extracted)

        # Build dependency graph across multi-claim answers (skip regex work for single-claim inputs)
        if len(all_claims) <= 1:
            dep_graph = {
                "nodes": [
                    {
                        "claim_id": c.id,
                        "claim_fingerprint": c.claim_fingerprint,
                        "entity": c.entity,
                        "attribute": c.attribute,
                        "dependencies": [],
                        "dependents": [],
                    }
                    for c in all_claims
                ],
                "edges": [],
                "adjacency": {c.id: [] for c in all_claims},
                "reverse_dependencies": {c.id: [] for c in all_claims},
            }
        else:
            dep_graph = build_claim_dependency_graph(all_claims)
            rev_deps = dep_graph.get("reverse_dependencies", {})
            for c in all_claims:
                c.dependencies = rev_deps.get(c.id, [])

        # Separate non-applicable claims vs factual triage claims
        non_applicable_claims = [
            c for c in all_claims
            if c.verifiability_status in {"opinion", "prediction", "hypothetical", "creative", "subjective", "non_verifiable"}
        ]
        factual_candidates = [c for c in all_claims if c not in non_applicable_claims]

        volatile_claims = factual_candidates if document else triage_claims(factual_candidates)
        if policy:
            volatile_claims = [claim for claim in volatile_claims if claim.type in policy.categories]
        metrics.inc_claims_checked(len(volatile_claims) + len(non_applicable_claims))

        # Run NOT_APPLICABLE claims deterministically via R0 (zero Tavily credit spend)
        settled_non_applicable: List[Claim] = []
        for na_claim in non_applicable_claims:
            settled_na = await self.verifier.verify_claim(na_claim, policy=policy)
            settled_non_applicable.append(settled_na)

        if not volatile_claims and not settled_non_applicable:
            empty_policy = evaluate_policy_result(policy, []) if policy else None
            return VerificationResult(
                claims=all_claims,
                summary=Summary(
                    total=total_extracted,
                    checked=0,
                    stale=0,
                    avg_score=100,
                    status="completed",
                    message="All extracted claims are static or non-volatile facts.",
                    extraction_status=extraction_res.status,
                    extraction_method=extraction_res.extraction_method,
                    provider_health=provider_health,
                    verification_mode=verification_mode,
                    engine_version=ENGINE_VERSION,
                ),
                status="completed",
                provider_health=provider_health,
                policy_evaluation=empty_policy,
                verification_id=verification_id,
                answer_generated_at=generated_at,
                verification_mode=verification_mode,
                repair_mode=effective_repair_mode,
                dependency_graph=dep_graph,
            )

        cache_allowed = (
            use_cache
            and not bypass_cache
            and self.cache is not None
            and (policy is None or getattr(policy, "cache_enabled", True))
        )
        cache_suffix = _policy_cache_key_suffix(policy, mode=verification_mode, generated_at=generated_at)

        async def verify_or_cache(c: Claim) -> Claim:
            cache_entity = (c.entity or (c.entities[0] if c.entities else "general"))
            cache_jur = c.jurisdiction or "global"
            if cache_allowed:
                try:
                    cached_obj = self.cache.get(
                        c.text,
                        category=c.type,
                        jurisdiction=cache_jur,
                        entity=cache_entity,
                        policy_scope=cache_suffix,
                    )
                except TypeError:
                    try:
                        cached_obj = self.cache.get(c.text)
                    except Exception:
                        cached_obj = None
                except Exception:
                    cached_obj = None
                if cached_obj is not None:
                    if policy is None or cached_result_is_eligible(cached_obj, policy):
                        cloned = cached_obj if isinstance(self.cache, SQLiteClaimCache) else (cached_obj.model_copy(deep=True) if hasattr(cached_obj, "model_copy") else cached_obj)
                        cloned.id = c.id
                        cloned.source_sentence = c.source_sentence
                        cloned.cached = True
                        cloned.dependencies = c.dependencies
                        cloned.verification_id = verification_id
                        if cloned.score is None:
                            cloned.score = calculate_score(cloned)
                        return cloned

            try:
                verified = await self.verifier.verify_claim(
                    c,
                    policy=policy,
                    generated_at=generated_at,
                    verification_mode=verification_mode,
                    v2_store=v2_store,
                    session_id=session_id,
                    latency_budget_ms=latency_budget_ms,
                    bypass_cache=bypass_cache,
                )
            except TypeError:
                # Backward-compatible call for minimal test mocks implementing verify_claim(claim, policy=policy)
                verified = await self.verifier.verify_claim(c, policy=policy) if policy else await self.verifier.verify_claim(c)

            if verified.score is None:
                verified.score = calculate_score(verified)
            verified.cached = False
            verified.verification_id = verification_id
            if not verified.canonical_verdict:
                verified.canonical_verdict = (
                    "SUPPORTED" if verified.verdict == "confirmed" else (
                        "CONFLICTING" if verified.verdict == "partially_supported" else (
                            "UNVERIFIABLE" if verified.verdict == "unverifiable" else "CONTRADICTED"
                        )
                    )
                )

            cat_def = category_registry.get(verified.type)
            if verified.freshness_half_life_seconds is None and cat_def.freshness_half_life_seconds is not None:
                verified.freshness_half_life_seconds = cat_def.freshness_half_life_seconds
            if verified.degradation_curve == "exponential" and cat_def.degradation_curve is not None:
                verified.degradation_curve = cat_def.degradation_curve
            verified.last_verified_at = verified.last_verified_at or utc_now_iso()

            dimensions = compute_score_dimensions(verified)
            if verified.freshness_breakdown is None:
                verified.freshness_breakdown = dimensions
            if verified.evidence_quality is None:
                verified.evidence_quality = dimensions.get("evidence_quality")
            if verified.recommended_check_interval is None:
                verified.recommended_check_interval = get_volatility_profile(
                    verified.volatility_class or "moderately_volatile"  # type: ignore[arg-type]
                ).verification_frequency_seconds

            # Cache verified claims AND clean no-evidence abstentions (using 300s short TTL); never cache transient API/retrieval failures.
            unverifiable_transient = (
                verified.verdict == "unverifiable"
                and str(verified.reason_code or "") in {"RETRIEVAL_ERROR", "BUDGET_EXHAUSTED", "VERIFICATION_EXCEPTION", "API_ERROR"}
            )
            if cache_allowed and not unverifiable_transient:
                try:
                    ttl = None
                    if verified.verdict == "unverifiable":
                        ttl = 300
                    elif policy and verified.type in policy.cache_ttl_seconds:
                        ttl = policy.cache_ttl_seconds[verified.type]
                    elif verified.volatility_class:
                        ttl = get_volatility_profile(verified.volatility_class).cache_ttl_seconds  # type: ignore[arg-type]
                    self.cache.set(
                        verified,
                        jurisdiction=cache_jur,
                        entity=cache_entity,
                        ttl_seconds=ttl,
                        policy_scope=cache_suffix,
                    )
                except TypeError:
                    try:
                        self.cache.set(verified)
                    except Exception:
                        pass
                except Exception:
                    pass
            return verified

        outcomes = await asyncio.gather(*(verify_or_cache(c) for c in volatile_claims), return_exceptions=True)

        final_claims: List[Claim] = list(settled_non_applicable)
        verification_error: Optional[str] = None
        for claim, outcome in zip(volatile_claims, outcomes):
            if isinstance(outcome, Exception):
                logger.error("Verification failed for claim %s: %s", claim.id, outcome)
                verification_error = str(outcome)
                claim.verdict = "unverifiable"
                claim.canonical_verdict = "UNVERIFIABLE"
                claim.reason_code = "VERIFICATION_EXCEPTION"
                claim.explanation = f"Verification error: {outcome}"
                claim.score = None
                claim.cached = False
                final_claims.append(claim)
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                final_claims.append(outcome)

        # Propagate dependency review flags from changed/contradicted prerequisite claims
        if dep_graph.get("edges"):
            changed_roots = [
                c.id for c in final_claims
                if c.canonical_verdict in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED", "CONFLICTING"}
                or c.verdict == "contradicted"
            ]
            impacted_map = propagate_dependency_review(dep_graph, changed_roots)
            for c in final_claims:
                if c.id in impacted_map:
                    c.requires_review = True
                    c.review_reason = (
                        f"Depends on prerequisite claim(s) {', '.join(impacted_map[c.id])} whose factual state changed or is contested."
                    )

        # Automatic Stale-Answer Repair
        repair_bundle = await repair_answer(
            answer_text=answer_text,
            claims=final_claims,
            repair_mode=effective_repair_mode,
        )

        # Summary & metrics
        stale_count = sum(1 for c in final_claims if c.verdict == "contradicted")
        unverifiable_count = sum(1 for c in final_claims if c.verdict == "unverifiable")
        metrics.inc_claims_stale(stale_count)

        legacy_counts: Dict[str, int] = {}
        canon_counts: Dict[str, int] = {}
        all_executions: List[Dict[str, Any]] = []
        temporal_timeline: List[Dict[str, Any]] = []
        for c in final_claims:
            legacy_counts[c.verdict] = legacy_counts.get(c.verdict, 0) + 1
            cv = c.canonical_verdict or "UNVERIFIABLE"
            canon_counts[cv] = canon_counts.get(cv, 0) + 1
            all_executions.extend(c.search_executions or [])
            if c.temporal_events:
                temporal_timeline.extend(c.temporal_events)

        v_methods = list({c.verification_method for c in final_claims if c.verification_method})
        verif_method = v_methods[0] if len(v_methods) == 1 else ("hybrid" if len(v_methods) > 1 else None)
        valid_scores = [c.score for c in final_claims if c.score is not None]
        avg_score: Optional[int] = int(round(sum(valid_scores) / len(valid_scores))) if valid_scores else None
        est_credits = round(sum(float(sx.get("estimated_credits") or 0.0) for sx in all_executions), 3)

        pipeline_status: PipelineStatus = "completed"
        message = f"Verification complete. Stale claims detected: {stale_count}."
        if final_claims and unverifiable_count == len(final_claims) and verification_error:
            pipeline_status = "verification_failed"
            avg_score = None
            message = f"External verification failed: {verification_error}"
        elif final_claims and unverifiable_count == len(final_claims) and not valid_scores:
            pipeline_status = "completed_with_warnings"
            avg_score = None
            message = "Web evidence was inconclusive or unavailable for all extracted claims."
        elif unverifiable_count > 0 or extraction_res.status == "partial":
            pipeline_status = "partially_verified" if unverifiable_count < len(final_claims) else "completed_with_warnings"
            message = f"Partially verified: {len(final_claims) - unverifiable_count}/{len(final_claims)} claims verified."
            if extraction_res.status == "partial":
                message += " (Extraction partially degraded)."

        summary = Summary(
            total=total_extracted,
            checked=len(final_claims),
            stale=stale_count,
            avg_score=avg_score,
            status=pipeline_status,
            message=message,
            extraction_status=extraction_res.status,
            extraction_method=extraction_res.extraction_method,
            verification_method=verif_method,
            provider_health=provider_health,
            verdict_counts=legacy_counts,
            canonical_verdict_counts=canon_counts,
            repaired_claims=repair_bundle.get("repaired_claims", 0),
            verification_mode=verification_mode,
            engine_version=ENGINE_VERSION,
            api_calls=len(all_executions),
            estimated_credits=est_credits,
        )

        policy_evaluation = evaluate_policy_result(policy, final_claims) if policy else None

        certificate = generate_answer_certificate_dict(
            verification_id=verification_id,
            answer_text=answer_text,
            claims=final_claims,
            policy_evaluation=policy_evaluation,
            correction_status=(
                "repaired"
                if repair_bundle.get("repaired_claims", 0) > 0
                else ("suggested" if any(r.get("correction_status") == "suggested" for r in repair_bundle.get("repair_records", [])) else "none")
            ),
        )

        def _build_v2_payload() -> tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], bool]:
            answer_hash = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()
            all_cached = bool(final_claims) and all(bool(c.cached) for c in final_claims)
            session_payload = {
                "session_id": session_id,
                "verification_id": verification_id,
                "owner_id": owner_id,
                "answer_text": answer_text,
                "answer_hash": answer_hash,
                "answer_generated_at": generated_at,
                "verification_mode": verification_mode,
                "repair_mode": effective_repair_mode,
                "corrected_answer": repair_bundle.get("corrected_answer"),
                "policy_id": policy.id if policy else None,
                "engine_version": ENGINE_VERSION,
                "rule_version": RULE_VERSION,
                "status": pipeline_status,
                "avg_freshness_score": avg_score,
                "created_at": utc_now_iso(),
                "completed_at": utc_now_iso(),
            }
            if all_cached:
                claim_dicts = [
                    {
                        "id": c.id,
                        "text": c.text,
                        "claim_fingerprint": c.claim_fingerprint,
                        "canonical_verdict": c.canonical_verdict,
                        "verdict": c.verdict,
                        "reason_code": c.reason_code,
                        "rule_id": c.rule_id,
                        "score": c.score,
                        "evidence_quality": c.evidence_quality,
                        "confidence": c.confidence,
                        "freshness_risk": c.freshness_risk,
                        "repair": c.repair,
                    }
                    for c in final_claims
                ]
            else:
                claim_dicts = [c.model_dump() for c in final_claims]
            dep_edges = [
                {
                    **edge,
                    "source_fingerprint": next((c.claim_fingerprint or c.id for c in final_claims if c.id == edge["source_claim_id"]), edge["source_claim_id"]),
                    "target_fingerprint": next((c.claim_fingerprint or c.id for c in final_claims if c.id == edge["target_claim_id"]), edge["target_claim_id"]),
                }
                for edge in (dep_graph.get("edges") or [])
            ]
            return session_payload, claim_dicts, dep_edges, all_cached

        # Persist legacy verification snapshots + FreshGate 2.0 relational audit records cleanly
        def _persist_legacy(external_conn: Any = None) -> None:
            record_claims(
                final_claims,
                policy=policy,
                duration_seconds=time.perf_counter() - verification_started,
                store=self.history_store,
                external_conn=external_conn,
            )

        def _persist_v2(external_conn: Any = None) -> None:
            session_payload, claim_dicts, dep_edges, all_cached = _build_v2_payload()
            if hasattr(v2_store, "save_complete_verification_batch"):
                v2_store.save_complete_verification_batch(
                    session_payload=session_payload,
                    claims=claim_dicts,
                    dep_edges=dep_edges,
                    certificate=certificate,
                    owner_id=owner_id,
                    policy_id=policy.id if policy else None,
                    lightweight=all_cached,
                    external_conn=external_conn,
                )
            else:
                v2_store.save_verification_session(session_payload)
                for c_d in claim_dicts:
                    v2_store.save_claim_bundle(
                        session_id=session_id,
                        claim=c_d,
                        evidence_items=c_d.get("evidence_items") or [],
                        search_executions=c_d.get("search_executions") or [],
                        decision_trace=c_d.get("decision_trace"),
                        policy_id=policy.id if policy else None,
                    )
                v2_store.save_dependencies(session_id, dep_edges)
                v2_store.save_certificate(certificate, session_id=session_id, owner_id=owner_id)

        shared_sqlite_db = (
            isinstance(self.history_store, SQLiteFeatureStore)
            and hasattr(v2_store, "db_path")
            and os.path.abspath(str(v2_store.db_path)) == os.path.abspath(str(self.history_store.db_path))
        )

        def _persist_combined_sqlite() -> None:
            with self.history_store._lock, self.history_store._connection(foreign_keys=False) as conn:  # type: ignore[union-attr]
                _persist_legacy(external_conn=conn)
                if not (all_cached_fast and isinstance(self.history_store, SQLiteFeatureStore)):
                    _persist_v2(external_conn=conn)
                else:
                    # Lightweight warm-hit session audit in same single SQLite commit (v2 certificate & revisions already stored on cold pass)
                    _persist_v2(external_conn=conn)

        all_cached_fast = bool(final_claims) and all(bool(c.cached) for c in final_claims)
        if shared_sqlite_db and all_cached_fast:
            _persist_combined_sqlite()
        elif shared_sqlite_db:
            await asyncio.to_thread(_persist_combined_sqlite)
        elif all_cached_fast:
            def _persist_warm() -> None:
                _persist_legacy()
                _persist_v2()

            try:
                await asyncio.to_thread(_persist_warm)
            except Exception:
                logger.exception("Warm persistence failed")
        else:
            res_p = await asyncio.gather(
                asyncio.to_thread(_persist_legacy),
                asyncio.to_thread(_persist_v2),
                return_exceptions=True,
            )
            for rp in res_p:
                if isinstance(rp, Exception):
                    logger.warning("Persistence sub-task error: %s", rp)

        qualities = [float(c.evidence_quality) for c in final_claims if c.evidence_quality is not None]
        risk_scores = [float((c.freshness_risk or {}).get("risk_score", 0.5)) for c in final_claims if c.freshness_risk]

        return VerificationResult(
            claims=final_claims,
            summary=summary,
            status=pipeline_status,
            error=verification_error or extraction_res.error,
            provider_health=provider_health,
            policy_evaluation=policy_evaluation,
            verification_id=verification_id,
            answer_generated_at=generated_at,
            verification_mode=verification_mode,
            repair_mode=effective_repair_mode,
            corrected_answer=repair_bundle.get("corrected_answer"),
            repair_records=repair_bundle.get("repair_records", []),
            dependency_graph=dep_graph,
            temporal_timeline=temporal_timeline,
            search_executions=all_executions,
            certificate=certificate,
            score_summary={
                "avg_freshness_score": avg_score,
                "avg_evidence_quality": round(sum(qualities) / len(qualities), 4) if qualities else None,
                "verification_confidence_label": "uncalibrated_heuristic",
            },
            freshness_risk_summary={
                "max_risk": round(max(risk_scores), 4) if risk_scores else None,
                "avg_risk": round(sum(risk_scores) / len(risk_scores), 4) if risk_scores else None,
                "high_risk_claims": [c.id for c in final_claims if (c.freshness_risk or {}).get("risk_band") in {"high", "critical"}],
            },
        )
