"""Watchtower 2.0 intelligence helpers: change classification, dependency cascading review, and revision tracking."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from core.risk import assess_freshness_risk
from core.schemas_v2 import utc_now_iso
from core.store_v2 import get_v2_store


def classify_watchtower_transition(
    *,
    previous_verdict: Optional[str],
    current_verdict: str,
    previous_canonical: Optional[str],
    current_canonical: str,
    api_error: Optional[str],
    source_revisions_changed: bool,
) -> str:
    """Explicitly separate genuine factual changes from API failures, source text edits, or uncertainty."""
    if api_error:
        return "temporary_api_failure"
    if current_canonical in {"STALE", "CONTRADICTED", "INCORRECT_AT_ORIGIN"} or current_verdict == "contradicted":
        if previous_verdict == "confirmed" or previous_canonical == "SUPPORTED":
            return "actual_factual_change" if source_revisions_changed else "newly_contradicted"
        if source_revisions_changed:
            return "source_content_change"
        return "unchanged"
    if current_canonical == "CONFLICTING" or current_verdict == "partially_supported":
        return "conflicting"
    if current_canonical == "UNVERIFIABLE" or current_verdict == "unverifiable":
        return "uncertainty"
    if current_canonical == "SUPPORTED" and previous_verdict in {"contradicted", "unverifiable", "partially_supported"}:
        return "newly_supported"
    if source_revisions_changed:
        return "source_content_change"
    return "unchanged"


def propagate_watchtower_dependencies(
    *,
    feature_store: Any,
    v2_store: Any,
    claim_fingerprint: str,
    owner_id: Optional[str],
    transition_kind: str,
) -> List[str]:
    """Flag downstream dependent monitored claims as requiring priority re-verification without altering their verdict."""
    if transition_kind not in {"actual_factual_change", "newly_contradicted", "conflicting"}:
        return []
    store = v2_store or get_v2_store()
    deps = store.get_dependent_fingerprints(claim_fingerprint)
    if not deps:
        return []

    target_fps = {str(d["target_fingerprint"]) for d in deps if d.get("target_fingerprint")}
    if not target_fps:
        return []

    flagged_ids: List[str] = []
    try:
        monitored = feature_store.list_monitored_claims(owner_id=owner_id)
    except Exception:
        monitored = []

    now = time.time()
    for mc in monitored:
        mc_fp = mc.get("claim_fingerprint")
        if mc_fp in target_fps and mc.get("id"):
            meta = dict(mc.get("metadata") or {})
            meta["requires_review"] = True
            meta["review_reason"] = f"Upstream dependency {claim_fingerprint} transitioned ({transition_kind})."
            meta["review_flagged_at"] = utc_now_iso()
            try:
                feature_store.save_monitored_claim({
                    **mc,
                    "metadata": meta,
                    "next_check_at": min(float(mc.get("next_check_at") or now), now),
                })
                flagged_ids.append(str(mc["id"]))
            except Exception:
                continue
    return flagged_ids


def record_watchtower_check_v2(
    *,
    feature_store: Any,
    v2_store: Any = None,
    monitored_claim: Dict[str, Any],
    verified_claim: Optional[Any],
    api_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist structured Watchtower check telemetry, schedule adaptive interval, and cascade dependency review."""
    store = v2_store or get_v2_store()
    prev_v = monitored_claim.get("last_verdict")
    prev_cv = (monitored_claim.get("metadata") or {}).get("last_canonical_verdict")
    curr_v = getattr(verified_claim, "verdict", prev_v or "unverifiable") if not api_error else (prev_v or "confirmed")
    curr_cv = getattr(verified_claim, "canonical_verdict", None) or (
        "UNVERIFIABLE" if api_error else ("SUPPORTED" if curr_v == "confirmed" else "CONTRADICTED")
    )

    rev_ids: List[str] = []
    if verified_claim and getattr(verified_claim, "evidence_items", None):
        rev_ids = [str(ev["source_revision_id"]) for ev in verified_claim.evidence_items if ev.get("source_revision_id")]
    prev_revs = set((monitored_claim.get("metadata") or {}).get("last_revision_ids") or [])
    revs_changed = bool(rev_ids and set(rev_ids) != prev_revs)

    transition_kind = classify_watchtower_transition(
        previous_verdict=prev_v,
        current_verdict=curr_v,
        previous_canonical=prev_cv,
        current_canonical=curr_cv,
        api_error=api_error,
        source_revisions_changed=revs_changed,
    )

    flagged = propagate_watchtower_dependencies(
        feature_store=feature_store,
        v2_store=store,
        claim_fingerprint=str(monitored_claim.get("claim_fingerprint") or ""),
        owner_id=monitored_claim.get("owner_id"),
        transition_kind=transition_kind,
    )

    events = list(getattr(verified_claim, "temporal_events", None) or []) if verified_claim else []
    te_id = events[0].get("event_id") if events else None

    vclass = (getattr(verified_claim, "volatility_class", None) if verified_claim else None) or monitored_claim.get("category") or "moderately_volatile"
    risk = assess_freshness_risk(
        volatility_class=vclass if vclass in {"static", "slowly_changing", "moderately_volatile", "highly_volatile", "real_time"} else "moderately_volatile",
        last_verified_at=utc_now_iso(),
        evidence_items=getattr(verified_claim, "evidence_items", None) if verified_claim else None,
        canonical_verdict=curr_cv,
    )

    store.save_watchtower_history({
        "monitored_claim_id": monitored_claim["id"],
        "owner_id": monitored_claim.get("owner_id"),
        "claim_fingerprint": monitored_claim.get("claim_fingerprint", ""),
        "previous_verdict": prev_v,
        "current_verdict": curr_v,
        "previous_canonical_verdict": prev_cv,
        "current_canonical_verdict": curr_cv,
        "transition_kind": transition_kind,
        "source_revision_ids": rev_ids,
        "temporal_event_id": te_id,
        "dependent_claims_flagged": flagged,
        "api_error": api_error,
        "metadata": {"recommended_interval_seconds": risk["recommended_interval_seconds"], "risk_score": risk["risk_score"]},
    })

    return {
        "transition_kind": transition_kind,
        "source_revisions_changed": revs_changed,
        "source_revision_ids": rev_ids,
        "dependent_claims_flagged": flagged,
        "recommended_interval_seconds": risk["recommended_interval_seconds"],
        "risk": risk,
        "preserved_previous_verdict_on_error": bool(api_error),
    }
