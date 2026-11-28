"""MongoDB persistence backend for FreshGate 2.0 domain objects (full parity with SQLiteV2Store)."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING, DESCENDING

from core.mongo import ensure_indexes, get_db
from core.schemas_v2 import canonical_json_hash, utc_now_iso


class MongoV2Store:
    """MongoDB / mongomock backend matching SQLiteV2Store contracts with strict owner isolation."""

    def __init__(self, db=None) -> None:
        self._db = db
        self._indexes_ensured = False

    def _get_db(self):
        db = self._db if self._db is not None else get_db()
        if not self._indexes_ensured:
            try:
                if self._db is None:
                    ensure_indexes()
                else:
                    self._ensure_db_indexes(db)
            except Exception:
                pass
            self._indexes_ensured = True
        return db

    @staticmethod
    def _ensure_db_indexes(db) -> None:
        db.verification_sessions.create_index("verification_id", unique=True)
        db.source_revisions.create_index([("canonical_url", ASCENDING), ("content_hash", ASCENDING)], unique=True)
        db.source_revisions.create_index("revision_id", unique=True)
        db.temporal_states.create_index([("entity", ASCENDING), ("attribute", ASCENDING), ("retrieved_at", DESCENDING)])
        db.temporal_events.create_index([("entity", ASCENDING), ("attribute", ASCENDING), ("detected_at", DESCENDING)])
        db.verification_certificates.create_index("verification_id", unique=True)

    @staticmethod
    def _strip_id(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not doc:
            return None
        cleaned = dict(doc)
        cleaned.pop("_id", None)
        return cleaned

    def save_source_revision(
        self,
        *,
        canonical_url: str,
        original_url: str,
        content_text: str,
        domain: str = "",
        title: Optional[str] = None,
        publisher: Optional[str] = None,
        source_type: str = "unknown",
        authority_score: float = 0.0,
        authority_tier: str = "unknown",
        independence_group_id: Optional[str] = None,
        extraction_method: str = "snippet_only",
        published_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        retrieved_at: Optional[str] = None,
        http_status: Optional[int] = None,
        failed_reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        db = self._get_db()
        now = retrieved_at or utc_now_iso()
        body = content_text or ""
        content_hash = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()
        revision_id = f"rev-{hashlib.sha256(f'{canonical_url}|{content_hash}'.encode('utf-8')).hexdigest()[:24]}"

        db.sources.update_one(
            {"canonical_url": canonical_url},
            {
                "$setOnInsert": {
                    "source_id": f"src-{hashlib.sha256(canonical_url.encode('utf-8')).hexdigest()[:20]}",
                    "canonical_url": canonical_url,
                    "original_url": original_url,
                    "domain": domain,
                    "first_seen_at": now,
                },
                "$set": {
                    "title": title,
                    "publisher": publisher,
                    "source_type": source_type,
                    "authority_score": float(authority_score),
                    "authority_tier": authority_tier,
                    "independence_group_id": independence_group_id,
                    "last_seen_at": now,
                },
            },
            upsert=True,
        )

        existing = db.source_revisions.find_one({"canonical_url": canonical_url, "content_hash": content_hash})
        if existing:
            return self._strip_id(existing) or {}

        latest = db.source_revisions.find_one({"canonical_url": canonical_url}, sort=[("retrieved_at", DESCENDING)])
        doc = {
            "revision_id": revision_id,
            "canonical_url": canonical_url,
            "original_url": original_url,
            "content_hash": content_hash,
            "parent_revision_id": latest["revision_id"] if latest else None,
            "domain": domain,
            "title": title,
            "content_text": body,
            "content_length": len(body),
            "extraction_method": extraction_method,
            "published_at": published_at,
            "updated_at": updated_at,
            "retrieved_at": now,
            "http_status": http_status,
            "failed_reason": failed_reason,
            "metadata_json": json.dumps(metadata or {}, default=str),
        }
        db.source_revisions.insert_one(dict(doc))
        return doc

    def get_source_revisions(self, canonical_url: str, limit: int = 20) -> List[Dict[str, Any]]:
        db = self._get_db()
        rows = db.source_revisions.find({"canonical_url": canonical_url}).sort("retrieved_at", DESCENDING).limit(limit)
        return [self._strip_id(r) or {} for r in rows]

    def get_revision_by_id(self, revision_id: str) -> Optional[Dict[str, Any]]:
        db = self._get_db()
        return self._strip_id(db.source_revisions.find_one({"revision_id": revision_id}))

    def upsert_temporal_state(
        self,
        *,
        entity: str,
        attribute: str,
        value_raw: str,
        value_normalized: Optional[Dict[str, Any]] = None,
        unit: Optional[str] = None,
        location: Optional[str] = None,
        jurisdiction: Optional[str] = None,
        valid_from: Optional[str] = None,
        valid_until: Optional[str] = None,
        boundary_uncertainty: bool = True,
        supporting_revision_ids: Optional[List[str]] = None,
        contradicting_revision_ids: Optional[List[str]] = None,
        retrieved_at: Optional[str] = None,
        confidence_note: str = "evidence_inferred",
    ) -> Dict[str, Any]:
        db = self._get_db()
        now = retrieved_at or utc_now_iso()
        norm_entity = (entity or "unknown").strip().lower()
        norm_attr = (attribute or "general").strip().lower()
        norm_val_key = json.dumps(value_normalized or value_raw, sort_keys=True, default=str)
        state_key = hashlib.sha256(
            f"{norm_entity}|{norm_attr}|{norm_val_key}|{location or ''}|{jurisdiction or ''}".encode("utf-8")
        ).hexdigest()[:24]
        state_id = f"tst-{state_key}"

        existing = db.temporal_states.find_one({"state_id": state_id})
        if existing:
            sup_ids = list(dict.fromkeys(json.loads(existing.get("supporting_revision_ids_json", "[]")) + (supporting_revision_ids or [])))
            con_ids = list(dict.fromkeys(json.loads(existing.get("contradicting_revision_ids_json", "[]")) + (contradicting_revision_ids or [])))
            db.temporal_states.update_one(
                {"state_id": state_id},
                {
                    "$set": {
                        "valid_from": existing.get("valid_from") or valid_from,
                        "valid_until": valid_until or existing.get("valid_until"),
                        "boundary_uncertainty": 0 if not boundary_uncertainty else existing.get("boundary_uncertainty", 1),
                        "supporting_revision_ids_json": json.dumps(sup_ids),
                        "contradicting_revision_ids_json": json.dumps(con_ids),
                        "updated_at": now,
                    }
                },
            )
        else:
            db.temporal_states.insert_one(
                {
                    "state_id": state_id,
                    "entity": norm_entity,
                    "attribute": norm_attr,
                    "state_key": state_key,
                    "value_raw": value_raw,
                    "value_normalized_json": json.dumps(value_normalized or {}, default=str),
                    "unit": unit,
                    "location": location,
                    "jurisdiction": jurisdiction,
                    "valid_from": valid_from,
                    "valid_until": valid_until,
                    "boundary_uncertainty": 1 if boundary_uncertainty else 0,
                    "supporting_revision_ids_json": json.dumps(supporting_revision_ids or []),
                    "contradicting_revision_ids_json": json.dumps(contradicting_revision_ids or []),
                    "superseded_by_state_id": None,
                    "retrieved_at": now,
                    "updated_at": now,
                    "confidence_note": confidence_note,
                }
            )
        return self._strip_id(db.temporal_states.find_one({"state_id": state_id})) or {}

    def link_superseded_state(self, old_state_id: str, new_state_id: str, effective_until: Optional[str] = None) -> None:
        db = self._get_db()
        existing = db.temporal_states.find_one({"state_id": old_state_id}) or {}
        db.temporal_states.update_one(
            {"state_id": old_state_id},
            {
                "$set": {
                    "superseded_by_state_id": new_state_id,
                    "valid_until": existing.get("valid_until") or effective_until,
                    "updated_at": utc_now_iso(),
                }
            },
        )

    def record_temporal_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        db = self._get_db()
        event_id = event.get("event_id") or f"tev-{uuid.uuid4().hex[:16]}"
        if db.temporal_events.find_one({"event_id": event_id}):
            return self._strip_id(db.temporal_events.find_one({"event_id": event_id})) or {}
        doc = {
            "event_id": event_id,
            "entity": (event.get("entity") or "unknown").lower(),
            "attribute": (event.get("attribute") or "general").lower(),
            "old_value_json": json.dumps(event.get("old_value"), default=str),
            "new_value_json": json.dumps(event.get("new_value"), default=str),
            "effective_date": event.get("effective_date"),
            "effective_date_range_json": json.dumps(event.get("effective_date_range") or {}, default=str),
            "detected_at": event.get("detected_at") or utc_now_iso(),
            "evidence_revision_id": event.get("evidence_revision_id"),
            "quotation": event.get("quotation"),
            "event_type": event.get("event_type") or "value_change",
            "monitored_claim_id": event.get("monitored_claim_id"),
            "claim_fingerprint": event.get("claim_fingerprint"),
            "metadata_json": json.dumps(event.get("metadata") or {}, default=str),
        }
        db.temporal_events.insert_one(dict(doc))
        return doc

    def query_temporal_history(self, entity: str, attribute: Optional[str] = None) -> Dict[str, Any]:
        db = self._get_db()
        norm_entity = (entity or "").strip().lower()
        q: Dict[str, Any] = {"entity": norm_entity}
        if attribute:
            q["attribute"] = attribute.strip().lower()
        states = [self._strip_id(r) or {} for r in db.temporal_states.find(q).sort("retrieved_at", ASCENDING)]
        events = [self._strip_id(r) or {} for r in db.temporal_events.find(q).sort("detected_at", ASCENDING)]
        return {"entity": norm_entity, "attribute": attribute, "states": states, "events": events}

    def list_recent_temporal_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        db = self._get_db()
        return [self._strip_id(r) or {} for r in db.temporal_events.find({}).sort("detected_at", DESCENDING).limit(limit)]

    def save_verification_session(self, payload: Dict[str, Any]) -> None:
        db = self._get_db()
        doc = {
            "session_id": payload["session_id"],
            "verification_id": payload["verification_id"],
            "owner_id": payload.get("owner_id"),
            "answer_text": payload.get("answer_text", ""),
            "answer_hash": payload.get("answer_hash", ""),
            "answer_generated_at": payload.get("answer_generated_at"),
            "verification_mode": payload.get("verification_mode", "standard"),
            "repair_mode": payload.get("repair_mode", "detection_only"),
            "corrected_answer": payload.get("corrected_answer"),
            "policy_id": payload.get("policy_id"),
            "policy_version": payload.get("policy_version"),
            "engine_version": payload.get("engine_version", "freshgate-2.0.0"),
            "rule_version": payload.get("rule_version", "rules-2.0.0"),
            "status": payload.get("status", "verified"),
            "avg_freshness_score": payload.get("avg_freshness_score"),
            "created_at": payload.get("created_at") or utc_now_iso(),
            "completed_at": payload.get("completed_at") or utc_now_iso(),
            "metadata_json": json.dumps(payload.get("metadata") or {}, default=str),
        }
        db.verification_sessions.replace_one({"session_id": payload["session_id"]}, doc, upsert=True)

    def save_claim_bundle(
        self,
        *,
        session_id: str,
        claim: Dict[str, Any],
        evidence_items: List[Dict[str, Any]],
        search_executions: List[Dict[str, Any]],
        decision_trace: Optional[Dict[str, Any]],
        policy_id: Optional[str] = None,
        policy_version: Optional[int] = None,
    ) -> None:
        db = self._get_db()
        now = utc_now_iso()
        claim_id = str(claim.get("id") or "c1")
        claim_fp = str(claim.get("claim_fingerprint") or canonical_json_hash(claim.get("text", ""))[:32])
        db.atomic_claims.insert_one(
            {
                "claim_record_id": f"clm-{uuid.uuid4().hex[:16]}",
                "session_id": session_id,
                "claim_id": claim_id,
                "claim_fingerprint": claim_fp,
                "original_statement": claim.get("text", ""),
                "normalized_statement": claim.get("normalized_text") or claim.get("text", ""),
                "claim_type": claim.get("type", "general"),
                "entity": claim.get("entity"),
                "attribute": claim.get("attribute"),
                "volatility_class": claim.get("volatility_class") or "moderately_volatile",
                "requires_review": 1 if claim.get("requires_review") else 0,
                "created_at": now,
            }
        )
        for ev in evidence_items:
            ev_doc = dict(ev)
            ev_doc.setdefault("session_id", session_id)
            ev_doc.setdefault("claim_id", claim_id)
            ev_doc.setdefault("evidence_id", f"ev-{uuid.uuid4().hex[:16]}")
            db.evidence_items.insert_one(ev_doc)
        for se in search_executions:
            se_doc = dict(se)
            se_doc.setdefault("session_id", session_id)
            se_doc.setdefault("claim_id", claim_id)
            se_doc.setdefault("execution_id", f"sx-{uuid.uuid4().hex[:16]}")
            db.search_executions.insert_one(se_doc)
        db.verdict_records.insert_one(
            {
                "verdict_record_id": f"vrd-{uuid.uuid4().hex[:16]}",
                "session_id": session_id,
                "claim_id": claim_id,
                "claim_fingerprint": claim_fp,
                "canonical_verdict": claim.get("canonical_verdict") or "UNVERIFIABLE",
                "legacy_verdict": claim.get("verdict") or "unverifiable",
                "reason_code": claim.get("reason_code") or "UNKNOWN",
                "freshness_score": float(claim.get("score") if claim.get("score") is not None else 50.0),
                "evidence_quality": float(claim.get("evidence_quality") if claim.get("evidence_quality") is not None else 0.0),
                "repair_status": (claim.get("repair") or {}).get("correction_status"),
                "recorded_at": now,
            }
        )
        if decision_trace:
            db.decision_traces.insert_one(
                {
                    "trace_id": str(decision_trace.get("trace_id") or f"trc-{uuid.uuid4().hex[:16]}"),
                    "session_id": session_id,
                    "claim_id": claim_id,
                    "claim_fingerprint": claim_fp,
                    "trace_json": json.dumps(decision_trace, default=str),
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                    "created_at": now,
                }
            )

    def save_dependencies(self, session_id: str, edges: List[Dict[str, Any]]) -> None:
        if not edges:
            return
        db = self._get_db()
        now = utc_now_iso()
        for edge in edges:
            db.claim_dependencies.insert_one({**edge, "session_id": session_id, "created_at": now})

    def get_dependent_fingerprints(self, source_fingerprint: str) -> List[Dict[str, Any]]:
        db = self._get_db()
        return [
            {"target_fingerprint": r.get("target_fingerprint"), "dependency_type": r.get("dependency_type"), "rationale": r.get("rationale")}
            for r in db.claim_dependencies.find({"source_fingerprint": source_fingerprint})
        ]

    def save_policy_version(self, *, policy_id: str, owner_id: Optional[str], config: Dict[str, Any]) -> Dict[str, Any]:
        db = self._get_db()
        latest = db.policy_versions.find_one({"policy_id": policy_id}, sort=[("version_number", DESCENDING)])
        next_ver = int(latest["version_number"]) + 1 if latest else 1
        pv_id = f"pv-{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        db.policy_versions.insert_one(
            {
                "policy_version_id": pv_id,
                "policy_id": policy_id,
                "owner_id": owner_id,
                "version_number": next_ver,
                "config_json": json.dumps(config, default=str),
                "created_at": now,
            }
        )
        return {"policy_version_id": pv_id, "policy_id": policy_id, "version_number": next_ver, "created_at": now}

    def save_watchtower_history(self, entry: Dict[str, Any]) -> None:
        db = self._get_db()
        db.watchtower_history.insert_one({**entry, "history_id": entry.get("history_id") or f"wh-{uuid.uuid4().hex[:16]}"})

    def save_certificate(self, certificate: Dict[str, Any], *, session_id: str, owner_id: Optional[str] = None) -> None:
        db = self._get_db()
        db.verification_certificates.replace_one(
            {"verification_id": certificate["verification_id"]},
            {
                "certificate_id": certificate["certificate_id"],
                "verification_id": certificate["verification_id"],
                "session_id": session_id,
                "owner_id": owner_id,
                "answer_hash": certificate["answer_hash"],
                "certificate_content_hash": certificate["certificate_content_hash"],
                "hmac_signature": certificate.get("hmac_signature"),
                "certificate": certificate,
                "created_at": certificate.get("verification_timestamp") or utc_now_iso(),
            },
            upsert=True,
        )

    def save_complete_verification_batch(
        self,
        *,
        session_payload: Dict[str, Any],
        claims: List[Dict[str, Any]],
        dep_edges: List[Dict[str, Any]],
        certificate: Dict[str, Any],
        owner_id: Optional[str] = None,
        policy_id: Optional[str] = None,
        policy_version: Optional[int] = None,
        lightweight: bool = False,
    ) -> None:
        db = self._get_db()
        session_id = session_payload["session_id"]
        now = utc_now_iso()
        self.save_verification_session(session_payload)
        verdict_docs = []
        atomic_docs = []
        evidence_docs = []
        search_docs = []
        trace_docs = []
        for c in claims:
            cid = str(c.get("id") or "c1")
            fp = str(c.get("claim_fingerprint") or canonical_json_hash(c.get("text", ""))[:32])
            verdict_docs.append({
                "verdict_record_id": f"vrd-{uuid.uuid4().hex[:16]}",
                "session_id": session_id,
                "claim_id": cid,
                "claim_fingerprint": fp,
                "canonical_verdict": c.get("canonical_verdict") or "UNVERIFIABLE",
                "legacy_verdict": c.get("verdict") or "unverifiable",
                "reason_code": c.get("reason_code") or "UNKNOWN",
                "freshness_score": float(c.get("score") if c.get("score") is not None else 50.0),
                "evidence_quality": float(c.get("evidence_quality") if c.get("evidence_quality") is not None else 0.0),
                "repair_status": (c.get("repair") or {}).get("correction_status"),
                "recorded_at": now,
            })
            if not lightweight:
                atomic_docs.append({
                    "claim_record_id": f"clm-{uuid.uuid4().hex[:16]}",
                    "session_id": session_id,
                    "claim_id": cid,
                    "claim_fingerprint": fp,
                    "original_statement": c.get("text", ""),
                    "normalized_statement": c.get("normalized_text") or c.get("text", ""),
                    "claim_type": c.get("type", "general"),
                    "entity": c.get("entity"),
                    "attribute": c.get("attribute"),
                    "volatility_class": c.get("volatility_class") or "moderately_volatile",
                    "requires_review": 1 if c.get("requires_review") else 0,
                    "created_at": now,
                })
                for ev in c.get("evidence_items") or []:
                    evidence_docs.append({**ev, "session_id": session_id, "claim_id": cid, "evidence_id": ev.get("evidence_id") or f"ev-{uuid.uuid4().hex[:16]}"})
                for sx in c.get("search_executions") or []:
                    search_docs.append({**sx, "session_id": session_id, "claim_id": cid, "execution_id": sx.get("execution_id") or f"sx-{uuid.uuid4().hex[:16]}"})
                if c.get("decision_trace"):
                    dt = c["decision_trace"]
                    trace_docs.append({
                        "trace_id": str(dt.get("trace_id") or f"trc-{uuid.uuid4().hex[:16]}"),
                        "session_id": session_id,
                        "claim_id": cid,
                        "claim_fingerprint": fp,
                        "trace_json": json.dumps(dt, default=str),
                        "policy_id": policy_id,
                        "policy_version": policy_version,
                        "created_at": now,
                    })
        if verdict_docs:
            db.verdict_records.insert_many(verdict_docs)
        if atomic_docs:
            db.atomic_claims.insert_many(atomic_docs)
        if evidence_docs:
            db.evidence_items.insert_many(evidence_docs)
        if search_docs:
            db.search_executions.insert_many(search_docs)
        if trace_docs:
            db.decision_traces.insert_many(trace_docs)
        if dep_edges:
            db.claim_dependencies.insert_many([{**edge, "session_id": session_id, "created_at": now} for edge in dep_edges])
        self.save_certificate(certificate, session_id=session_id, owner_id=owner_id)

    def get_certificate(self, verification_id: str, owner_id: Optional[str] = None, *, allow_all: bool = False) -> Optional[Dict[str, Any]]:
        db = self._get_db()
        q: Dict[str, Any] = {"verification_id": verification_id}
        if not allow_all:
            if owner_id:
                q["$or"] = [{"owner_id": owner_id}, {"owner_id": None}]
            else:
                q["owner_id"] = None
        doc = db.verification_certificates.find_one(q)
        return doc.get("certificate") if doc else None

    def get_replay_artifacts(self, verification_id: Optional[str] = None, claim_fingerprint: Optional[str] = None, owner_id: Optional[str] = None, *, allow_all: bool = False) -> Dict[str, Any]:
        db = self._get_db()
        session = None
        owner_filter: Dict[str, Any] = {}
        if not allow_all:
            owner_filter = {"$or": [{"owner_id": owner_id}, {"owner_id": None}]} if owner_id else {"owner_id": None}
        if verification_id:
            session = self._strip_id(db.verification_sessions.find_one({"verification_id": verification_id, **owner_filter}))
        elif claim_fingerprint:
            ac = db.atomic_claims.find_one({"claim_fingerprint": claim_fingerprint}, sort=[("created_at", DESCENDING)])
            if ac:
                session = self._strip_id(db.verification_sessions.find_one({"session_id": ac["session_id"], **owner_filter}))
        if not session:
            return {"found": False, "historical_complete": False, "session": None, "traces": [], "search_executions": [], "evidence": [], "revisions": []}
        sid = session["session_id"]
        traces = [json.loads(r["trace_json"]) for r in db.decision_traces.find({"session_id": sid})]
        searches = [self._strip_id(r) or {} for r in db.search_executions.find({"session_id": sid})]
        evidence = [self._strip_id(r) or {} for r in db.evidence_items.find({"session_id": sid})]
        rev_ids = list(dict.fromkeys(ev.get("revision_id") for ev in evidence if ev.get("revision_id")))
        revisions = [r for rid in rev_ids if (r := self.get_revision_by_id(rid)) is not None]
        return {
            "found": True,
            "historical_complete": bool(traces and evidence),
            "session": session,
            "traces": traces,
            "search_executions": searches,
            "evidence": evidence,
            "revisions": revisions,
        }

    def get_intelligence_metrics(self, owner_id: Optional[str] = None) -> Dict[str, Any]:
        db = self._get_db()
        session_q = {"owner_id": owner_id} if owner_id else {}
        sessions = list(db.verification_sessions.find(session_q))
        sids = [s["session_id"] for s in sessions]
        vr_q = {"session_id": {"$in": sids}} if owner_id else {}
        verdicts = list(db.verdict_records.find(vr_q))
        counts: Dict[str, int] = {}
        repaired = 0
        for v in verdicts:
            cv = v.get("canonical_verdict", "UNVERIFIABLE")
            counts[cv] = counts.get(cv, 0) + 1
            if v.get("repair_status") == "repaired":
                repaired += 1
        se_q = {"session_id": {"$in": sids}} if owner_id else {}
        searches = list(db.search_executions.find(se_q))
        hits = sum(1 for s in searches if s.get("cache_status") == "hit")
        calls = len(searches)
        return {
            "answers_verified": len(sessions),
            "claims_verified": len(verdicts),
            "stale_claims_detected": counts.get("STALE", 0),
            "originally_incorrect_claims_detected": counts.get("INCORRECT_AT_ORIGIN", 0),
            "current_contradictions": counts.get("CONTRADICTED", 0),
            "conflicting_claims": counts.get("CONFLICTING", 0),
            "unverifiable_claims": counts.get("UNVERIFIABLE", 0),
            "supported_claims": counts.get("SUPPORTED", 0),
            "claims_automatically_repaired": repaired,
            "watchtower_change_events": db.temporal_events.count_documents({}),
            "source_revisions": db.source_revisions.count_documents({}),
            "tavily_requests": calls,
            "tavily_cache_hits": hits,
            "tavily_cache_hit_rate": round((hits / calls) * 100.0, 2) if calls else 0.0,
            "tavily_estimated_credits": round(sum(float(s.get("estimated_credits") or 0.0) for s in searches), 3),
            "avg_search_latency_ms": round(sum(float(s.get("duration_ms") or 0.0) for s in searches) / calls, 2) if calls else 0.0,
            "verdict_breakdown": counts,
        }
