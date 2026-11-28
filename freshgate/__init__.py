"""FreshGate 2.0 Lightweight Python SDK.

Supports local in-process verification or remote FreshGate API server usage with a unified
developer-friendly interface:

    import freshgate
    result = freshgate.verify(answer, generated_at="2026-01-15")
    print(result.verdict)
    print(result.freshness_score)
    print(result.corrected_answer)
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from core.certificates import verify_certificate_integrity
from core.models import VerificationResult
from core.persistence import SQLiteFeatureStore
from core.pipeline import FreshGatePipeline
from core.policies import get_policy
from core.policy_models import PolicyConfig
from core.replay import replay_historical_v2
from core.schemas_v2 import RepairMode, VerificationMode
from core.store_v2 import get_v2_store
from core.temporal_graph import TemporalTruthGraph


@dataclass
class SDKVerificationResponse:
    """Ergonomic wrapper over VerificationResult exposing top-level verdict, freshness_score, and repair fields."""

    result: VerificationResult

    @property
    def verdict(self) -> str:
        claims = self.result.claims or []
        if not claims:
            return "confirmed" if self.result.status == "no_claims_detected" else "unverifiable"
        verdicts = [c.canonical_verdict or c.verdict for c in claims]
        for priority in ("STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED", "contradicted", "CONFLICTING", "partially_supported", "UNVERIFIABLE", "unverifiable", "SUPPORTED", "confirmed", "NOT_APPLICABLE"):
            if priority in verdicts:
                return priority
        return str(claims[0].canonical_verdict or claims[0].verdict)

    @property
    def legacy_verdict(self) -> str:
        claims = self.result.claims or []
        if not claims:
            return "confirmed" if self.result.status == "no_claims_detected" else "unverifiable"
        for priority in ("contradicted", "partially_supported", "unverifiable", "confirmed"):
            if any(c.verdict == priority for c in claims):
                return priority
        return str(claims[0].verdict)

    @property
    def freshness_score(self) -> Optional[int]:
        return self.result.summary.avg_score

    @property
    def corrected_answer(self) -> Optional[str]:
        if self.result.corrected_answer:
            return self.result.corrected_answer
        suggestions = [
            r.get("corrected_statement")
            for r in (self.result.repair_records or [])
            if r.get("corrected_statement")
        ]
        if suggestions:
            return " ".join(suggestions)
        return None

    @property
    def claims(self):
        return self.result.claims

    @property
    def certificate(self) -> Optional[Dict[str, Any]]:
        return self.result.certificate

    @property
    def decision_traces(self) -> List[Dict[str, Any]]:
        return [c.decision_trace for c in (self.result.claims or []) if c.decision_trace]

    @property
    def verification_id(self) -> Optional[str]:
        return self.result.verification_id

    def to_dict(self) -> Dict[str, Any]:
        return self.result.model_dump()


class FreshGateSDK:
    """Unified developer client for verification, batch checks, Watchtower monitoring, replay, policies, and evidence."""

    def __init__(
        self,
        *,
        pipeline: Optional[FreshGatePipeline] = None,
        feature_store: Optional[SQLiteFeatureStore] = None,
        v2_store: Optional[Any] = None,
    ) -> None:
        self.v2_store = v2_store or get_v2_store()
        self.feature_store = feature_store or SQLiteFeatureStore()
        self.pipeline = pipeline or FreshGatePipeline(history_store=self.feature_store, v2_store=self.v2_store)

    def _resolve_policy(self, policy: Optional[PolicyConfig | str | Dict[str, Any]]) -> Optional[PolicyConfig]:
        if policy is None:
            return None
        if isinstance(policy, PolicyConfig):
            return policy
        if isinstance(policy, dict):
            return PolicyConfig.model_validate(policy)
        if isinstance(policy, str):
            return get_policy(policy, store=self.feature_store)
        return None

    async def verify_async(
        self,
        answer: str,
        *,
        generated_at: Optional[str] = None,
        mode: VerificationMode = "standard",
        repair_mode: Optional[RepairMode] = None,
        policy: Optional[PolicyConfig | str | Dict[str, Any]] = None,
        owner_id: Optional[str] = None,
        bypass_cache: bool = False,
        latency_budget_ms: Optional[int] = None,
    ) -> SDKVerificationResponse:
        pol = self._resolve_policy(policy)
        res = await self.pipeline.verify(
            answer,
            policy=pol,
            owner_id=owner_id,
            generated_at=generated_at,
            mode=mode,
            repair_mode=repair_mode,
            bypass_cache=bypass_cache,
            latency_budget_ms=latency_budget_ms,
        )
        return SDKVerificationResponse(result=res)

    def verify(self, answer: str, **kwargs: Any) -> SDKVerificationResponse:
        return _run_sync(self.verify_async(answer, **kwargs))

    async def verify_batch_async(
        self,
        answers: Iterable[str],
        *,
        generated_at: Optional[str] = None,
        mode: VerificationMode = "standard",
        repair_mode: Optional[RepairMode] = None,
        policy: Optional[PolicyConfig | str | Dict[str, Any]] = None,
    ) -> List[SDKVerificationResponse]:
        pol = self._resolve_policy(policy)
        tasks = [
            self.pipeline.verify(
                ans,
                policy=pol,
                generated_at=generated_at,
                mode=mode,
                repair_mode=repair_mode,
            )
            for ans in answers
        ]
        results = await asyncio.gather(*tasks)
        return [SDKVerificationResponse(result=r) for r in results]

    def verify_batch(self, answers: Iterable[str], **kwargs: Any) -> List[SDKVerificationResponse]:
        return _run_sync(self.verify_batch_async(answers, **kwargs))

    def monitor_claim(
        self,
        claim_text: str,
        *,
        category: str = "general",
        monitoring_interval: int = 3600,
        policy_id: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.feature_store.save_monitored_claim({
            "claim_text": claim_text,
            "category": category,
            "monitoring_interval": monitoring_interval,
            "policy_id": policy_id,
            "owner_id": owner_id,
        })

    def replay_historical(self, *, verification_id: Optional[str] = None, claim_fingerprint: Optional[str] = None) -> Dict[str, Any]:
        return replay_historical_v2(
            verification_id=verification_id,
            claim_fingerprint=claim_fingerprint,
            store=self.feature_store,
            v2_store=self.v2_store,
        )

    def query_temporal_graph(self, entity: str, attribute: Optional[str] = None, *, claimed_value: Optional[str] = None, generated_at: Optional[str] = None) -> Dict[str, Any]:
        return TemporalTruthGraph(store=self.v2_store).inspect_entity_attribute(
            entity,
            attribute,
            claimed_value=claimed_value,
            generated_at=generated_at,
        )

    def retrieve_evidence(self, canonical_url: str) -> List[Dict[str, Any]]:
        return self.v2_store.get_source_revisions(canonical_url)

    def verify_certificate(self, certificate: Dict[str, Any], *, answer_text: Optional[str] = None, signing_key: Optional[str] = None) -> Dict[str, Any]:
        return verify_certificate_integrity(certificate, answer_text=answer_text, signing_key=signing_key)


def _run_sync(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


_default_sdk: Optional[FreshGateSDK] = None


def _get_default_sdk() -> FreshGateSDK:
    global _default_sdk
    if _default_sdk is None:
        _default_sdk = FreshGateSDK()
    return _default_sdk


def verify(answer: str, **kwargs: Any) -> SDKVerificationResponse:
    return _get_default_sdk().verify(answer, **kwargs)


async def verify_async(answer: str, **kwargs: Any) -> SDKVerificationResponse:
    return await _get_default_sdk().verify_async(answer, **kwargs)


def verify_batch(answers: Iterable[str], **kwargs: Any) -> List[SDKVerificationResponse]:
    return _get_default_sdk().verify_batch(answers, **kwargs)
