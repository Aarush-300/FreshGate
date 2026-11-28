"""Read-only comparison and timeline services for immutable snapshots."""

from __future__ import annotations

from typing import Any, Optional

from core.history import get_claim_history
from core.persistence import SQLiteFeatureStore, get_feature_store


def _source_map(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result = {}
    for source in snapshot.get("sources", []):
        url = source.get("url")
        if url:
            result[url] = source
    return result


def compare_snapshots(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    before_sources = _source_map(previous)
    after_sources = _source_map(current)
    old_urls, new_urls = set(before_sources), set(after_sources)
    common = old_urls & new_urls
    changed_sources = [
        {"url": url, "previous": before_sources[url], "current": after_sources[url]}
        for url in sorted(common)
        if any(before_sources[url].get(key) != after_sources[url].get(key) for key in ("snippet", "published", "authority_score"))
    ]
    before_metadata = previous.get("metadata") or {}
    current_metadata = current.get("metadata") or {}
    before_components = before_metadata.get("score_components") or {}
    current_components = current_metadata.get("score_components") or {}
    before_policy = previous.get("policy_id")
    current_policy = current.get("policy_id")
    before_policy_revision = before_metadata.get("policy_updated_at")
    current_policy_revision = current_metadata.get("policy_updated_at")
    return {
        "previous": previous,
        "current": current,
        "verdict": {"previous": previous.get("verdict"), "current": current.get("verdict"), "changed": previous.get("verdict") != current.get("verdict")},
        "freshness_score": {
            "previous": previous.get("freshness_score"),
            "current": current.get("freshness_score"),
            "delta": (current.get("freshness_score") - previous.get("freshness_score"))
            if previous.get("freshness_score") is not None and current.get("freshness_score") is not None else None,
        },
        "sources": {
            "added": [after_sources[url] for url in sorted(new_urls - old_urls)],
            "removed": [before_sources[url] for url in sorted(old_urls - new_urls)],
            "changed": changed_sources,
            "authority": {
                "previous": before_components.get("source_authority"),
                "current": current_components.get("source_authority"),
            },
            "recency": {
                "previous": before_components.get("evidence_recency"),
                "current": current_components.get("evidence_recency"),
            },
            "agreement": {
                "previous": before_components.get("evidence_agreement"),
                "current": current_components.get("evidence_agreement"),
            },
        },
        "correction": {"previous": before_metadata.get("correction"), "current": current_metadata.get("correction")},
        "policy": {
            "previous_id": before_policy,
            "current_id": current_policy,
            "previous_name": before_metadata.get("policy_name"),
            "current_name": current_metadata.get("policy_name"),
            "previous_revision": before_policy_revision,
            "current_revision": current_policy_revision,
            "changed": before_policy != current_policy or before_policy_revision != current_policy_revision,
        },
        "evidence_changed": bool(new_urls != old_urls or changed_sources),
    }


def replay_claim(
    fingerprint: str,
    *,
    limit: int = 100,
    offset: int = 0,
    store: Optional[SQLiteFeatureStore] = None,
) -> dict[str, Any]:
    repository = store or get_feature_store()
    snapshots = repository.list_snapshots(fingerprint, limit, offset, newest_first=False)
    latest = repository.list_snapshots(fingerprint, 2, 0, newest_first=True)
    latest_comparison = compare_snapshots(latest[1], latest[0]) if len(latest) >= 2 else None
    return {
        "claim_fingerprint": fingerprint,
        "snapshots": snapshots,
        "total": repository.count_snapshots(fingerprint),
        "limit": limit,
        "offset": offset,
        "latest_comparison": latest_comparison,
    }


def compare_by_id(
    fingerprint: str,
    from_id: str,
    to_id: str,
    store: Optional[SQLiteFeatureStore] = None,
) -> Optional[dict[str, Any]]:
    repository = store or get_feature_store()
    previous = repository.get_snapshot(from_id) or repository.get_snapshot_by_verification_id(from_id)
    current = repository.get_snapshot(to_id) or repository.get_snapshot_by_verification_id(to_id)
    if not previous or not current:
        return None
    if previous["claim_fingerprint"] != fingerprint or current["claim_fingerprint"] != fingerprint:
        return None
    return compare_snapshots(previous, current)


def replay_timeline(
    fingerprint: str,
    *,
    limit: int = 100,
    offset: int = 0,
    store: Optional[SQLiteFeatureStore] = None,
) -> dict[str, Any]:
    repository = store or get_feature_store()
    snapshot_count = repository.count_snapshots(fingerprint)
    all_snapshots = []
    for page_offset in range(0, snapshot_count, 1000):
        all_snapshots.extend(repository.list_snapshots(fingerprint, 1000, page_offset, newest_first=False))
    all_alerts = []
    page_offset = 0
    while True:
        page = repository.list_alerts(1000, page_offset, False)
        all_alerts.extend(page)
        if len(page) < 1000:
            break
        page_offset += 1000
    matching_alerts = [
        alert for alert in all_alerts
        if (alert.get("metadata") or {}).get("claim_fingerprint") == fingerprint
    ]
    events = [
        {"event_type": "verification", "timestamp": row["checked_at"], "verification": row}
        for row in all_snapshots
    ] + [
        {"event_type": "alert", "timestamp": row["created_at"], "alert": row}
        for row in matching_alerts
    ]
    events.sort(key=lambda event: (event["timestamp"], event["event_type"]))
    return {
        "claim_fingerprint": fingerprint,
        "events": events[offset:offset + limit],
        "limit": limit,
        "offset": offset,
        "total": snapshot_count + len(matching_alerts),
    }


def replay_historical_v2(
    *,
    verification_id: Optional[str] = None,
    claim_fingerprint: Optional[str] = None,
    store: Any = None,
    v2_store: Any = None,
    owner_id: Optional[str] = None,
    allow_all: bool = False,
) -> Dict[str, Any]:
    """Offline Historical Replay 2.0 making ZERO external network calls.

    Reconstructs original answer, extracted claims, SearchExecutionRecords, immutable source
    revisions, validated quotations, deterministic rules, policy version, and decision trace,
    and explicitly discloses replay limitations on legacy records lacking v2 metadata.
    """
    from core.store_v2 import get_v2_store

    v2 = v2_store or get_v2_store()
    fstore = store or get_feature_store()
    artifacts = v2.get_replay_artifacts(verification_id=verification_id, claim_fingerprint=claim_fingerprint, owner_id=owner_id, allow_all=allow_all)
    legacy = replay_verification_snapshots(claim_fingerprint, store=fstore, owner_id=None if allow_all else owner_id) if claim_fingerprint else {"history": []}

    limitations: list[str] = []
    if not artifacts.get("found"):
        limitations.append("No FreshGate 2.0 verification session metadata found; showing legacy snapshot history only if available.")
        if not legacy.get("history"):
            limitations.append("No historical verification snapshots recorded for identifier.")
    elif not artifacts.get("historical_complete"):
        limitations.append("Partial FreshGate 2.0 record: missing full source revisions or decision trace.")

    return {
        "mode": "historical_offline_replay",
        "network_calls_made": 0,
        "verification_id": verification_id,
        "claim_fingerprint": claim_fingerprint,
        "found": bool(artifacts.get("found") or legacy.get("history")),
        "replay_limitations": limitations,
        "session": artifacts.get("session"),
        "traces": artifacts.get("traces", []),
        "search_executions": artifacts.get("search_executions", []),
        "evidence": artifacts.get("evidence", []),
        "source_revisions": artifacts.get("revisions", []),
        "legacy_history": legacy.get("history", []),
    }


async def replay_live_reverify_v2(
    *,
    verification_id: Optional[str] = None,
    claim_fingerprint: Optional[str] = None,
    pipeline: Any = None,
    store: Any = None,
    v2_store: Any = None,
    owner_id: Optional[str] = None,
    allow_all: bool = False,
) -> Dict[str, Any]:
    """Live Re-Verification 2.0 comparing frozen historical verification against live execution."""
    historical = replay_historical_v2(
        verification_id=verification_id,
        claim_fingerprint=claim_fingerprint,
        store=store,
        v2_store=v2_store,
        owner_id=owner_id,
        allow_all=allow_all,
    )
    session = historical.get("session") or {}
    answer_text = session.get("answer_text")
    if not answer_text and historical.get("legacy_history"):
        answer_text = historical["legacy_history"][0].get("claim_text")

    if not answer_text:
        return {
            "mode": "live_reverification",
            "error": "No original answer or claim text found to re-verify.",
            "historical": historical,
        }

    if pipeline is None:
        from core.pipeline import FreshGatePipeline
        pipeline = FreshGatePipeline(history_store=store, v2_store=v2_store)

    live_res = await pipeline.verify(
        answer_text,
        owner_id=owner_id,
        generated_at=session.get("answer_generated_at"),
        mode=session.get("verification_mode") or "standard",
        bypass_cache=True,
    )

    prev_traces = historical.get("traces") or []
    prev_verdicts = {t.get("claim_id"): t.get("final_canonical_verdict") for t in prev_traces}
    prev_scores = {t.get("claim_id"): t.get("freshness_score") for t in prev_traces}
    prev_rev_ids = {r.get("revision_id") for r in (historical.get("source_revisions") or []) if r.get("revision_id")}

    curr_rev_ids = set()
    claim_diffs = []
    for c in live_res.claims:
        for ev in c.evidence_items or []:
            if ev.get("source_revision_id"):
                curr_rev_ids.add(ev["source_revision_id"])
        prev_v = prev_verdicts.get(c.id) or (historical["legacy_history"][0].get("verdict") if historical.get("legacy_history") else None)
        prev_s = prev_scores.get(c.id) or (historical["legacy_history"][0].get("freshness_score") if historical.get("legacy_history") else None)
        claim_diffs.append({
            "claim_id": c.id,
            "claim_text": c.text,
            "previous_verdict": prev_v,
            "current_verdict": c.canonical_verdict or c.verdict,
            "verdict_changed": (prev_v is not None and prev_v != (c.canonical_verdict or c.verdict)),
            "previous_score": prev_s,
            "current_score": c.score,
            "score_delta": (c.score - prev_s) if (c.score is not None and prev_s is not None) else None,
            "temporal_events": c.temporal_events,
        })

    return {
        "mode": "live_reverification",
        "historical_verification_id": session.get("verification_id") or verification_id,
        "live_verification_id": live_res.verification_id,
        "claim_diffs": claim_diffs,
        "revision_diff": {
            "previous_count": len(prev_rev_ids),
            "current_count": len(curr_rev_ids),
            "added_revision_ids": sorted(curr_rev_ids - prev_rev_ids),
            "retained_revision_ids": sorted(curr_rev_ids & prev_rev_ids),
        },
        "temporal_events_detected": live_res.temporal_timeline,
        "live_result": live_res.model_dump(),
        "historical": historical,
    }
