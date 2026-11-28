"""Temporal Truth Graph engine over SQLiteV2Store / MongoV2Store.

Maintains versioned `(entity, attribute)` state nodes, validity intervals, uncertainty bounds,
superseded links, and transition events so FreshGate can answer correctness-at-origin,
current correctness, transition window, replacement state, and supporting revisions.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional

from core.schemas_v2 import TemporalInterval, utc_now_iso
from core.store_v2 import get_v2_store
from core.temporal import compare_dates_granularity_aware


class TemporalTruthGraph:
    """Relational knowledge graph of factual `(entity, attribute)` states over time."""

    def __init__(self, store=None, db_path: Optional[str] = None) -> None:
        self.store = store if store is not None else get_v2_store(db_path)

    def record_claim_state(
        self,
        *,
        entity: Optional[str],
        attribute: Optional[str],
        claimed_value: Optional[Any],
        unit: Optional[str] = None,
        location: Optional[str] = None,
        jurisdiction: Optional[str] = None,
        canonical_verdict: str,
        evidence_items: List[Dict[str, Any]],
        temporal_analysis: Dict[str, Any],
        current_value_candidate: Optional[Any] = None,
        monitored_claim_id: Optional[str] = None,
        claim_fingerprint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update the Temporal Truth Graph with observed factual states and any established transitions."""
        if not entity:
            return {"recorded": False, "reason": "missing_entity", "events": []}

        ent = entity.strip().lower()
        attr = (attribute or "factual_statement").strip().lower()
        now = utc_now_iso()
        events_created: List[Dict[str, Any]] = []

        sup_revs = [
            str(ev["source_revision_id"])
            for ev in evidence_items
            if ev.get("stance") == "supports" and ev.get("source_revision_id")
        ]
        con_revs = [
            str(ev["source_revision_id"])
            for ev in evidence_items
            if ev.get("stance") in {"contradicts", "supersedes"} and ev.get("source_revision_id")
        ]

        claimed_str = str(claimed_value) if claimed_value is not None else ""
        eff_date = temporal_analysis.get("effective_change_date")
        itv = temporal_analysis.get("effective_interval") or {}
        uncertain = bool(itv.get("uncertain", True))

        if canonical_verdict == "SUPPORTED" and claimed_str:
            state = self.store.upsert_temporal_state(
                entity=ent,
                attribute=attr,
                value_raw=claimed_str,
                value_normalized={"value": claimed_str, "unit": unit},
                unit=unit,
                location=location,
                jurisdiction=jurisdiction,
                valid_from=None,
                valid_until=None,
                boundary_uncertainty=uncertain,
                supporting_revision_ids=sup_revs,
                retrieved_at=now,
                confidence_note="supported_by_validated_evidence",
            )
            return {"recorded": True, "active_state": state, "events": events_created}

        if canonical_verdict == "STALE":
            old_state = None
            if claimed_str:
                old_state = self.store.upsert_temporal_state(
                    entity=ent,
                    attribute=attr,
                    value_raw=claimed_str,
                    value_normalized={"value": claimed_str, "unit": unit},
                    unit=unit,
                    location=location,
                    jurisdiction=jurisdiction,
                    valid_until=eff_date,
                    boundary_uncertainty=uncertain,
                    supporting_revision_ids=sup_revs,
                    contradicting_revision_ids=con_revs,
                    retrieved_at=now,
                    confidence_note="historical_state_superseded",
                )
            new_val = str(current_value_candidate or "updated_value_in_evidence")
            new_state = self.store.upsert_temporal_state(
                entity=ent,
                attribute=attr,
                value_raw=new_val,
                value_normalized={"value": new_val, "unit": unit},
                unit=unit,
                location=location,
                jurisdiction=jurisdiction,
                valid_from=eff_date,
                boundary_uncertainty=uncertain,
                supporting_revision_ids=con_revs,
                retrieved_at=now,
                confidence_note="superseding_current_state",
            )
            if old_state:
                self.store.link_superseded_state(old_state["state_id"], new_state["state_id"], effective_until=eff_date)

            quote = next((ev.get("quotation") for ev in evidence_items if ev.get("stance") in {"contradicts", "supersedes"} and ev.get("quotation")), None)
            ev_row = self.store.record_temporal_event(
                {
                    "event_id": f"tev-{uuid.uuid4().hex[:16]}",
                    "entity": ent,
                    "attribute": attr,
                    "old_value": claimed_str or None,
                    "new_value": new_val,
                    "effective_date": eff_date,
                    "effective_date_range": itv if itv else TemporalInterval(granularity="unknown", uncertain=True).model_dump(),
                    "detected_at": now,
                    "evidence_revision_id": con_revs[0] if con_revs else None,
                    "quotation": quote,
                    "event_type": "material_transition",
                    "monitored_claim_id": monitored_claim_id,
                    "claim_fingerprint": claim_fingerprint,
                }
            )
            events_created.append(ev_row)
            return {"recorded": True, "old_state": old_state, "active_state": new_state, "events": events_created}

        if canonical_verdict in {"INCORRECT_AT_ORIGIN", "CONTRADICTED"} and current_value_candidate:
            new_state = self.store.upsert_temporal_state(
                entity=ent,
                attribute=attr,
                value_raw=str(current_value_candidate),
                value_normalized={"value": str(current_value_candidate), "unit": unit},
                unit=unit,
                location=location,
                jurisdiction=jurisdiction,
                valid_from=eff_date,
                boundary_uncertainty=uncertain,
                supporting_revision_ids=con_revs,
                retrieved_at=now,
                confidence_note=f"established_via_{canonical_verdict.lower()}",
            )
            return {"recorded": True, "active_state": new_state, "events": events_created}

        return {"recorded": False, "reason": f"verdict_{canonical_verdict.lower()}_not_committed_as_state", "events": events_created}

    def inspect_entity_attribute(self, entity: str, attribute: Optional[str] = None, *, claimed_value: Optional[str] = None, generated_at: Optional[str] = None) -> Dict[str, Any]:
        """Answer the 6 canonical Temporal Truth Graph queries without inventing uncertain dates."""
        history = self.store.query_temporal_history(entity, attribute)
        states: List[Dict[str, Any]] = history.get("states", [])
        events: List[Dict[str, Any]] = history.get("events", [])

        active_states = [s for s in states if not s.get("superseded_by_state_id")]
        replacement_state = active_states[-1] if active_states else (states[-1] if states else None)

        correct_at_origin: Any = "unknown"
        correct_today: Any = "unknown"
        outdated_when: Any = None
        certainty = "historical_unknown"

        if claimed_value and states:
            matching_states = [s for s in states if str(s.get("value_raw", "")).strip().lower() == str(claimed_value).strip().lower()]
            if matching_states:
                st = matching_states[-1]
                correct_today = not bool(st.get("superseded_by_state_id"))
                outdated_when = st.get("valid_until")
                if generated_at:
                    if st.get("valid_until"):
                        cmp_v = compare_dates_granularity_aware(generated_at, st["valid_until"])
                        correct_at_origin = (cmp_v in {-1, 0}) if cmp_v is not None else "unknown"
                    else:
                        correct_at_origin = True
            elif replacement_state:
                correct_today = False
                if replacement_state.get("valid_from") and generated_at:
                    cmp_new = compare_dates_granularity_aware(generated_at, replacement_state["valid_from"])
                    if cmp_new == -1 and events:
                        correct_at_origin = True
                    elif cmp_new == 1:
                        correct_at_origin = False

        if events:
            latest_ev = events[-1]
            outdated_when = outdated_when or latest_ev.get("effective_date") or json.loads(latest_ev.get("effective_date_range_json") or "{}")
            rng = json.loads(latest_ev.get("effective_date_range_json") or "{}")
            certainty = "established_exact" if (latest_ev.get("effective_date") and not rng.get("uncertain", True)) else "established_range"
        elif states:
            certainty = "transition_unbounded"

        return {
            "entity": history["entity"],
            "attribute": attribute,
            "was_correct_at_origin": correct_at_origin,
            "is_correct_today": correct_today,
            "when_became_outdated": outdated_when,
            "replacement_state": replacement_state,
            "establishing_evidence_events": events,
            "temporal_certainty": certainty,
            "states": states,
            "events": events,
        }
