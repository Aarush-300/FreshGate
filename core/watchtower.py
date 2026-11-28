"""Persistent scheduled reverification for monitored claims."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable, Optional

from core.config import FreshGateConfig, get_config
from core.models import Claim, VerificationResult, Source
from core.history import save_claim_snapshot
from core.persistence import SQLiteFeatureStore, get_feature_store
from core.pipeline import FreshGatePipeline
from core.policies import get_policy
from core.audit_helpers import write_audit
from core.scorer import compute_temporal_decay

try:
    from pymongo.errors import PyMongoError
except ImportError:  # pragma: no cover - pymongo is a runtime requirement
    PyMongoError = OSError

logger = logging.getLogger(__name__)


class WatchtowerService:
    def __init__(
        self,
        store: Optional[SQLiteFeatureStore] = None,
        pipeline: Optional[FreshGatePipeline] = None,
        config: Optional[FreshGateConfig] = None,
        pipeline_resolver: Optional[Callable[[Optional[str]], Awaitable[FreshGatePipeline]]] = None,
    ):
        self._store = store
        self.pipeline = pipeline
        self._owns_pipeline = pipeline is None
        self._resolver = pipeline_resolver
        self.config = config or get_config()
        self._semaphore = asyncio.Semaphore(self.config.watchtower_max_concurrency)
        self._run_lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()
        self._email_service = None

    @property
    def store(self) -> SQLiteFeatureStore:
        return self._store or get_feature_store()

    async def start(self) -> None:
        if not self.config.watchtower_enabled or (self._task and not self._task.done()):
            return
        self._stopping.clear()
        # Expired leases are eligible for pickup immediately after a restart.
        self._task = asyncio.create_task(self._scheduler_loop(), name="freshgate-watchtower")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._owns_pipeline and self.pipeline is not None:
            client = getattr(getattr(self.pipeline, "verifier", None), "tavily_client", None)
            if client is not None and hasattr(client, "aclose"):
                try:
                    await client.aclose()
                except (RuntimeError, Exception) as exc:
                    logger.debug("Error during watchtower pipeline client teardown: %s", exc)
            self.pipeline = None

    async def _scheduler_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.run_due_checks()
            except asyncio.CancelledError:
                raise
            except PyMongoError as exc:
                logger.warning("Watchtower is waiting for MongoDB; checks will retry: %s", exc)
            except Exception:
                logger.exception("Watchtower scheduler iteration failed")
            try:
                await self.run_due_email_reports()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Watchtower email report runner iteration failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.config.watchtower_poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def run_due_checks(self) -> list[dict[str, Any]]:
        if self._run_lock.locked():
            return []
        async with self._run_lock:
            rows = await asyncio.to_thread(
                self.store.claim_due_monitored_claims,
                self.config.watchtower_max_concurrency,
                self.config.watchtower_lease_seconds,
            )
            if not rows:
                return []

            # Phase 4: Priority queue - sort by flip probability descending
            claims_for_sorting = []
            for row in rows:
                claim = Claim(
                    id=row["id"],
                    text=row["claim_text"],
                    type=row["category"],
                    volatility_score=row.get("volatility_score", 0.5),
                    evidence_gap=row.get("evidence_gap", 0.5),
                    freshness_half_life_seconds=row.get("freshness_half_life_seconds"),
                    degradation_curve=row.get("degradation_curve", "exponential"),
                    last_verified_at=row.get("last_verified_at"),
                )
                claims_for_sorting.append((claim, row))

            # Sort by flip probability (highest first)
            claims_for_sorting.sort(key=lambda x: self.calculate_flip_probability(x[0]), reverse=True)
            sorted_rows = [row for _, row in claims_for_sorting]

            return list(await asyncio.gather(*(self._check_leased(row) for row in sorted_rows)))

    async def check_now(self, claim_id: str, owner_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        target_store = (
            self.store.for_owner(owner_id)
            if (owner_id and hasattr(self.store, "for_owner"))
            else self.store
        )
        row = await asyncio.to_thread(
            target_store.claim_monitored_claim,
            claim_id,
            self.config.watchtower_lease_seconds,
            None,
            True,
        )
        if row is None:
            current = await asyncio.to_thread(target_store.get_monitored_claim, claim_id)
            if current is None:
                return None
            raise RuntimeError("A check is already running or monitoring is disabled")
        return await self._check_leased(row)

    async def _get_pipeline(self, owner_id: Optional[str] = None) -> tuple[FreshGatePipeline, bool]:
        if self.pipeline is not None:
            return self.pipeline, False
        if self._resolver is not None:
            return await self._resolver(owner_id), True
        if not (self.config.is_openai_configured and self.config.is_tavily_configured):
            raise RuntimeError("Scheduled checks require server-configured OPENAI_API_KEY and TAVILY_API_KEY")
        self.pipeline = FreshGatePipeline()
        return self.pipeline, False

    @staticmethod
    def _transient_failure(result: VerificationResult) -> Optional[str]:
        for provider, state in (result.provider_health or {}).items():
            if state in {"missing_credentials", "rate_limited", "unavailable", "error", "degraded"}:
                return f"{provider} provider is {state}"
        for claim in result.claims:
            explanation = (claim.explanation or "").lower()
            markers = ("timed out", "timeout", "rate limit", "rate-limited", "service was unreachable", "network error", "provider unavailable")
            if any(marker in explanation for marker in markers):
                return claim.explanation
        if result.status in {"verification_failed", "extraction_failed"}:
            return result.error or result.status
        return None

    @staticmethod
    def _evidence(claim: Claim) -> list[dict[str, Any]]:
        return [source.model_dump() for source in claim.sources]

    def _retry_delay(self, retry_count: int, interval: int) -> int:
        if retry_count >= self.config.watchtower_max_retries:
            return interval
        return min(interval, self.config.watchtower_retry_base_seconds * (2 ** max(0, retry_count - 1)))

    @staticmethod
    def _transition_reason(previous: Optional[str], current: str, old_score: Optional[int], new_score: Optional[int], threshold: int, old_sources: list[dict], new_sources: list[dict]) -> Optional[str]:
        if previous == "confirmed" and current in {"contradicted", "partially_supported"}:
            return f"Verdict changed from {previous} to {current}"
        if old_score is not None and old_score >= threshold and new_score is not None and new_score < threshold:
            return f"Freshness score dropped below the configured threshold ({threshold})"
        old_urls = {source.get("url") for source in old_sources if source.get("url")}
        new_urls = {source.get("url") for source in new_sources if source.get("url")}
        if old_urls and new_urls:
            changed = len(old_urls ^ new_urls) / max(len(old_urls | new_urls), 1)
            if changed >= 0.5:
                return "Evidence sources changed materially"
        return None

    async def _check_leased(self, row: dict[str, Any]) -> dict[str, Any]:
        token = row.get("lease_token")
        started = time.perf_counter()
        checked_at = time.time()
        retry_count = int(row.get("retry_count", 0))
        metadata = dict(row.get("metadata") or {})
        owner_id = row.get("owner_id")
        store = (
            self.store.for_owner(owner_id)
            if hasattr(self.store, "for_owner")
            else self.store
        )
        active_pipeline = None
        is_ephemeral = False
        try:
            async with self._semaphore:
                policy = (
                    await asyncio.to_thread(get_policy, row["policy_id"], store=store)
                    if row.get("policy_id")
                    else None
                )
                if row.get("policy_id") and (policy is None or not policy.enabled):
                    raise RuntimeError("The associated policy no longer exists or is disabled")
                active_pipeline, is_ephemeral = await self._get_pipeline(owner_id)
                result = await active_pipeline.verify(row["claim_text"], policy=policy, owner_id=owner_id)
            failure = self._transient_failure(result)
            target = next((claim for claim in result.claims if claim.type == row["category"]), None)
            if target is None and result.claims:
                target = result.claims[0]
            if failure:
                raise RuntimeError(failure)
            if target is None:
                raise RuntimeError("Verification did not produce a claim for monitoring")

            new_evidence = self._evidence(target)
            old_evidence = metadata.get("last_evidence", [])
            threshold = int(metadata.get("alert_score_threshold", 60))
            current_verdict = target.verdict or "unverifiable"
            if current_verdict == "unverifiable":
                retry_count += 1
                if retry_count < self.config.watchtower_max_retries:
                    raise _InsufficientEvidence(target.explanation or "Evidence was inconclusive", retry_count)

            previous_verdict = row.get("last_verdict")
            previous_score = row.get("last_score")
            reason = self._transition_reason(
                previous_verdict, current_verdict, previous_score, target.score, threshold, old_evidence, new_evidence
            )
            if previous_verdict and previous_verdict != "unverifiable" and current_verdict == "unverifiable":
                reason = "Repeated checks could not find sufficient evidence"
            elif previous_verdict == "unverifiable" and current_verdict == "unverifiable":
                reason = None

            snapshot = await asyncio.to_thread(
                store.get_snapshot_by_verification_id, target.verification_id
            ) if target.verification_id else None
            if snapshot is None:
                snapshot = await asyncio.to_thread(
                    save_claim_snapshot,
                    target,
                    policy=policy,
                    duration_seconds=time.perf_counter() - started,
                    fingerprint=row["claim_fingerprint"],
                    metadata={"watchtower_claim_id": row["id"]},
                    store=store,
                )
            verification_id = snapshot["verification_id"]
            if reason:
                transition_key = hashlib.sha256(
                    f"{previous_verdict}:{current_verdict}:{reason}".encode("utf-8")
                ).hexdigest()
                alert_store = store
                await asyncio.to_thread(alert_store.save_alert, {
                    "monitored_claim_id": row["id"],
                    "previous_verdict": previous_verdict,
                    "current_verdict": current_verdict,
                    "previous_score": previous_score,
                    "current_score": target.score,
                    "reason": reason,
                    "old_evidence": old_evidence,
                    "new_evidence": new_evidence,
                    "created_at": checked_at,
                    "transition_key": transition_key,
                    "metadata": {"claim_fingerprint": row["claim_fingerprint"], "verification_id": verification_id},
                })
            metadata["last_evidence"] = new_evidence
            metadata["last_policy_evaluation"] = result.policy_evaluation
            metadata["last_canonical_verdict"] = getattr(target, "canonical_verdict", None)
            v2_interval = int(row["monitoring_interval"])
            try:
                from core.watchtower_v2 import record_watchtower_check_v2
                v2_check = await asyncio.to_thread(
                    record_watchtower_check_v2,
                    feature_store=self.store,
                    monitored_claim=row,
                    verified_claim=target,
                    api_error=None,
                )
                metadata["last_revision_ids"] = v2_check.get("source_revision_ids", [])
                metadata["last_transition_kind"] = v2_check.get("transition_kind")
                metadata["last_freshness_risk"] = v2_check.get("risk")
                if v2_check.get("dependent_claims_flagged"):
                    metadata["last_dependent_claims_flagged"] = v2_check["dependent_claims_flagged"]
                if v2_check.get("recommended_interval_seconds"):
                    v2_interval = max(300, min(int(row["monitoring_interval"]), int(v2_check["recommended_interval_seconds"])))
            except Exception:
                logger.debug("Watchtower v2 telemetry persistence skipped", exc_info=True)
            await asyncio.to_thread(
                self.store.finish_monitored_claim,
                row["id"], token, checked_at=checked_at,
                successful_at=checked_at,
                next_check_at=checked_at + v2_interval,
                verdict=current_verdict, score=target.score, metadata=metadata, retry_count=0,
            )
            latency_ms = int((time.perf_counter() - started) * 1000)
            await write_audit(
                result,
                text=row["claim_text"],
                source="watchtower",
                mode=None,
                latency_ms=latency_ms,
                corr_id=None,
                owner_id=owner_id,
            )
            return {"claim_id": row["id"], "status": "completed", "verdict": current_verdict, "alert": bool(reason)}
        except _InsufficientEvidence as exc:
            delay = self._retry_delay(exc.retry_count, int(row["monitoring_interval"]))
            await asyncio.to_thread(
                self.store.finish_monitored_claim,
                row["id"], token, checked_at=checked_at, next_check_at=checked_at + delay,
                error=str(exc), retry_count=exc.retry_count,
            )
            return {"claim_id": row["id"], "status": "retrying", "error": str(exc), "retry_count": exc.retry_count}
        except Exception as exc:
            msg = str(exc)
            try:
                from core.watchtower_v2 import record_watchtower_check_v2
                await asyncio.to_thread(
                    record_watchtower_check_v2,
                    feature_store=self.store,
                    monitored_claim=row,
                    verified_claim=None,
                    api_error=msg,
                )
            except Exception:
                pass
            if msg.startswith("Add your AI provider"):
                delay = int(row["monitoring_interval"])
            else:
                retry_count += 1
                delay = self._retry_delay(retry_count, int(row["monitoring_interval"]))
            await asyncio.to_thread(
                self.store.finish_monitored_claim,
                row["id"], token, checked_at=checked_at, next_check_at=checked_at + delay,
                error=msg, retry_count=retry_count,
            )
            logger.warning("Watchtower check failed for %s: %s", row["id"], exc)
            return {"claim_id": row["id"], "status": "failed", "error": msg, "retry_count": retry_count}
        finally:
            if is_ephemeral and active_pipeline and hasattr(active_pipeline, "verifier") and hasattr(active_pipeline.verifier, "tavily_client"):
                await active_pipeline.verifier.tavily_client.aclose()

    # Phase 4: Predictive Monitoring Methods
    def predict_optimal_check_interval(self, claim: Claim) -> int:
        """
        Predict optimal check interval based on claim volatility, evidence freshness, and half-life.

        Returns interval in seconds.
        """
        if claim.volatility_score > 0.7:
            half_life = claim.freshness_half_life_seconds or 86400
            return min(half_life, 3600)  # Max 1 hour for high volatility
        return claim.freshness_half_life_seconds or 86400  # Default 24 hours

    def calculate_flip_probability(self, claim: Claim) -> float:
        """
        Calculate probability that claim's verdict will flip on next verification.

        Based on:
        - volatility_score: inherent volatility of the claim type (0-1)
        - evidence_gap: confidence in evidence coverage (0-1, lower is better)
        - temporal decay: how fresh the evidence is (0-1, lower is better)
        """
        from core.scorer import compute_temporal_decay

        volatility = max(0.0, min(1.0, claim.volatility_score))
        evidence_confidence = 1.0 - max(0.0, min(1.0, claim.evidence_gap))
        temporal_freshness = compute_temporal_decay(claim)

        # Probability increases with volatility, decreases with evidence coverage and freshness
        base_prob = volatility * (1.0 - evidence_confidence) * (1.0 - temporal_freshness)

        # Scale to 0-1 range
        return max(0.0, min(1.0, base_prob))

    def get_priority_queue_order(self, claims: list[Claim]) -> list[Claim]:
        """
        Sort claims by flip probability descending for priority checking.

        High-probability claims are checked first within concurrency limit.
        """
        return sorted(claims, key=lambda c: self.calculate_flip_probability(c), reverse=True)

    # Phase 6: Email Integration
    async def _get_email_service(self):
        """Get or create email service instance."""
        if self._email_service is None:
            from core.email import get_email_service
            self._email_service = get_email_service(self.config)
        return self._email_service

    async def send_scheduled_report(
        self,
        owner_id: Optional[str] = None,
        recipient_email: Optional[str] = None,
    ) -> bool:
        """
        Generate and send scheduled watchtower report via email.

        Returns True if email sent successfully.
        """
        email_service = await self._get_email_service()
        if not email_service._is_configured():
            logger.warning("Email not configured, skipping scheduled report")
            return False

        # Get all monitored claims for this owner
        store = self.store.for_owner(owner_id) if (owner_id and hasattr(self.store, "for_owner")) else self.store
        # Store listings are paginated; a digest must include every enrolled claim.
        monitored = []
        while True:
            page = await asyncio.to_thread(store.list_monitored_claims, 100, len(monitored))
            monitored.extend(page)
            if len(page) < 100:
                break

        claims = []
        alerts = []
        for row in monitored:
            snapshot = await asyncio.to_thread(store.get_latest_snapshot, row["claim_fingerprint"])
            metadata = row.get("metadata") or {}
            # Enrollment stores a baseline on the monitored row without creating a
            # snapshot. Failed checks also leave the last successful result intact.
            verified_at = row.get("last_successful_at") or row.get("last_checked_at")
            use_snapshot = snapshot is not None and (
                row.get("last_verdict") is None
                or (snapshot.get("checked_at") or 0) >= (verified_at or 0)
            )
            if use_snapshot:
                verdict = snapshot.get("verdict")
                score = snapshot.get("freshness_score")
                sources = snapshot.get("sources", [])
                verified_at = snapshot.get("checked_at")
            else:
                verdict = row.get("last_verdict")
                score = row.get("last_score")
                sources = metadata.get("last_evidence", [])
            if isinstance(verified_at, (int, float)):
                verified_at = datetime.fromtimestamp(verified_at, timezone.utc).isoformat()
            claims.append(Claim(
                id=row["id"], text=row["claim_text"], type=row["category"],
                verdict=verdict, score=score,
                sources=[Source(**source) for source in sources],
                last_verified_at=verified_at,
                volatility_score=row.get("volatility_score", 0.5),
                evidence_gap=row.get("evidence_gap", 0.5),
                predicted_flip_probability=row.get("predicted_flip_probability"),
                recommended_check_interval=row.get("recommended_check_interval"),
            ))

        # Only unacknowledged alerts belong in the active-alert summary.
        offset = 0
        while True:
            page = await asyncio.to_thread(store.list_alerts, 100, offset, True)
            for alert in page:
                alerts.append({
                    "title": f"Verdict Change: {alert['previous_verdict']} ? {alert['current_verdict']}",
                    "message": alert["reason"],
                })
            offset += len(page)
            if len(page) < 100:
                break

        # Send report to target recipient or admin email
        target_recipient = recipient_email or self.config.admin_email
        if target_recipient:
            return await email_service.send_watchtower_report(
                to=[target_recipient],
                claims=claims,
                alerts=alerts,
            )
        return False

    async def run_due_email_reports(self) -> list[str]:
        """Check for users whose scheduled email digests are due and send them."""
        email_service = await self._get_email_service()
        if not email_service._is_configured():
            return []

        fs = self.store
        if not hasattr(fs, "get_all_email_schedules"):
            fs = get_feature_store()
        if not hasattr(fs, "get_all_email_schedules"):
            return []

        schedules = await asyncio.to_thread(fs.get_all_email_schedules)
        if not schedules:
            return []

        now = time.time()
        sent_recipients: list[str] = []

        for item in schedules:
            user_id = item.get("user_id")
            recipient = item.get("recipient_email") or self.config.admin_email
            if not recipient:
                continue

            interval_seconds = item.get("interval_seconds")
            if not interval_seconds:
                cron = item.get("cron_expression")
                if cron == "0 */6 * * *":
                    interval_seconds = 21600
                elif cron == "0 */12 * * *":
                    interval_seconds = 43200
                elif cron == "0 9 * * 1":
                    interval_seconds = 604800
                else:
                    interval_seconds = 86400

            next_run_at = item.get("next_run_at")
            last_sent_at = item.get("last_sent_at")

            is_due = False
            if next_run_at is not None:
                is_due = now >= next_run_at
            elif last_sent_at is not None:
                is_due = (now - last_sent_at) >= interval_seconds
            else:
                # First run: initialize next_run_at
                await asyncio.to_thread(
                    fs.update_user_metadata,
                    user_id,
                    {"email_schedule": {**item, "next_run_at": now + interval_seconds}},
                )
                continue

            if is_due:
                try:
                    success = await self.send_scheduled_report(
                        owner_id=user_id,
                        recipient_email=recipient,
                    )
                    if not success:
                        continue
                    sent_recipients.append(recipient)
                    await asyncio.to_thread(
                        fs.update_user_metadata,
                        user_id,
                        {
                            "email_schedule": {
                                **item,
                                "last_sent_at": now,
                                "next_run_at": now + interval_seconds,
                            }
                        },
                    )
                except Exception as err:
                    logger.error("Failed to run scheduled email report for %s: %s", recipient, err)

        return sent_recipients


class _InsufficientEvidence(Exception):
    def __init__(self, message: str, retry_count: int):
        super().__init__(message)
        self.retry_count = retry_count
