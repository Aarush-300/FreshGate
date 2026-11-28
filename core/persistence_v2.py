"""FreshGate 2.0 relational storage, immutable source revisions, Temporal Truth Graph, and non-destructive schema v4 migration.

Works side-by-side with legacy ``SQLiteFeatureStore`` and ``MongoFeatureStore`` without altering or
deleting existing v1-v3 records (users, policies, monitored_claims, verification_snapshots, alerts).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, Dict, Iterable, List, Optional

from core.schemas_v2 import canonical_json_hash, utc_now_iso

logger = logging.getLogger("freshgate.persistence_v2")

V2_SCHEMA_VERSION = 4

V2_ROLLBACK_SQL = """
DROP TRIGGER IF EXISTS source_revisions_no_update;
DROP TRIGGER IF EXISTS source_revisions_no_delete;
DROP TABLE IF EXISTS verification_certificates;
DROP TABLE IF EXISTS watchtower_history;
DROP TABLE IF EXISTS policy_versions;
DROP TABLE IF EXISTS decision_traces;
DROP TABLE IF EXISTS search_executions;
DROP TABLE IF EXISTS verdict_records;
DROP TABLE IF EXISTS temporal_events;
DROP TABLE IF EXISTS temporal_states;
DROP TABLE IF EXISTS validated_quotations;
DROP TABLE IF EXISTS evidence_items;
DROP TABLE IF EXISTS source_revisions;
DROP TABLE IF EXISTS sources;
DROP TABLE IF EXISTS claim_dependencies;
DROP TABLE IF EXISTS atomic_claims;
DROP TABLE IF EXISTS verification_sessions;
DELETE FROM schema_migrations WHERE version = 4;
"""

V2_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at REAL NOT NULL,
        description TEXT NOT NULL,
        rollback_sql TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS verification_sessions (
        session_id TEXT PRIMARY KEY,
        verification_id TEXT NOT NULL,
        owner_id TEXT,
        answer_text TEXT NOT NULL,
        answer_hash TEXT NOT NULL,
        answer_generated_at TEXT,
        verification_mode TEXT NOT NULL DEFAULT 'standard',
        repair_mode TEXT NOT NULL DEFAULT 'detection_only',
        corrected_answer TEXT,
        policy_id TEXT,
        policy_version INTEGER,
        engine_version TEXT NOT NULL,
        rule_version TEXT NOT NULL,
        status TEXT NOT NULL,
        avg_freshness_score REAL,
        created_at TEXT NOT NULL,
        completed_at TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS atomic_claims (
        claim_record_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        claim_fingerprint TEXT NOT NULL,
        original_statement TEXT NOT NULL,
        normalized_statement TEXT NOT NULL,
        claim_type TEXT NOT NULL,
        entity TEXT,
        attribute TEXT,
        claimed_value_json TEXT,
        unit TEXT,
        location TEXT,
        jurisdiction TEXT,
        product_version TEXT,
        explicit_temporal_refs_json TEXT NOT NULL DEFAULT '[]',
        answer_generated_at TEXT,
        volatility_class TEXT NOT NULL DEFAULT 'moderately_volatile',
        verification_priority INTEGER NOT NULL DEFAULT 50,
        verifiability_status TEXT NOT NULL DEFAULT 'factual',
        requires_review INTEGER NOT NULL DEFAULT 0,
        review_reason TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS claim_dependencies (
        edge_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        source_claim_id TEXT NOT NULL,
        target_claim_id TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL,
        target_fingerprint TEXT NOT NULL,
        dependency_type TEXT NOT NULL,
        rationale TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL DEFAULT 0.7,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sources (
        source_id TEXT PRIMARY KEY,
        canonical_url TEXT NOT NULL UNIQUE,
        original_url TEXT NOT NULL,
        domain TEXT NOT NULL,
        title TEXT,
        publisher TEXT,
        source_type TEXT NOT NULL DEFAULT 'unknown',
        authority_score REAL NOT NULL DEFAULT 0.0,
        authority_tier TEXT NOT NULL DEFAULT 'unknown',
        independence_group_id TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_revisions (
        revision_id TEXT PRIMARY KEY,
        canonical_url TEXT NOT NULL,
        original_url TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        parent_revision_id TEXT,
        domain TEXT NOT NULL DEFAULT '',
        title TEXT,
        content_text TEXT NOT NULL DEFAULT '',
        content_length INTEGER NOT NULL DEFAULT 0,
        extraction_method TEXT NOT NULL DEFAULT 'snippet_only',
        published_at TEXT,
        updated_at TEXT,
        retrieved_at TEXT NOT NULL,
        http_status INTEGER,
        failed_reason TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(canonical_url, content_hash)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS source_revisions_no_update
    BEFORE UPDATE ON source_revisions
    BEGIN
        SELECT RAISE(ABORT, 'source_revisions are immutable and cannot be updated');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS source_revisions_no_delete
    BEFORE DELETE ON source_revisions
    BEGIN
        SELECT RAISE(ABORT, 'source_revisions are immutable and cannot be deleted');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS evidence_items (
        evidence_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        source_id TEXT,
        revision_id TEXT,
        canonical_url TEXT NOT NULL,
        original_url TEXT NOT NULL,
        domain TEXT NOT NULL,
        publisher TEXT,
        source_type TEXT NOT NULL DEFAULT 'unknown',
        published_at TEXT,
        updated_at TEXT,
        retrieved_at TEXT NOT NULL,
        effective_at TEXT,
        temporal_interval_json TEXT NOT NULL DEFAULT '{}',
        quotation TEXT,
        quotation_offsets_json TEXT NOT NULL DEFAULT '{}',
        quote_validation_status TEXT NOT NULL DEFAULT 'unvalidated_no_content',
        content_hash TEXT,
        stance TEXT NOT NULL DEFAULT 'contextual',
        authority_score REAL NOT NULL DEFAULT 0.0,
        temporal_relevance REAL NOT NULL DEFAULT 0.5,
        extraction_status TEXT NOT NULL DEFAULT 'metadata_only',
        independence_group_id TEXT,
        evidence_quality REAL NOT NULL DEFAULT 0.0,
        rejection_reason TEXT,
        unknown_fields_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS validated_quotations (
        quotation_id TEXT PRIMARY KEY,
        evidence_id TEXT NOT NULL,
        revision_id TEXT,
        claim_id TEXT NOT NULL,
        quotation_text TEXT NOT NULL,
        char_start INTEGER,
        char_end INTEGER,
        normalization_method TEXT NOT NULL DEFAULT 'none',
        validation_status TEXT NOT NULL,
        matched_excerpt TEXT,
        validated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS temporal_states (
        state_id TEXT PRIMARY KEY,
        entity TEXT NOT NULL,
        attribute TEXT NOT NULL,
        state_key TEXT NOT NULL,
        value_raw TEXT NOT NULL,
        value_normalized_json TEXT NOT NULL DEFAULT '{}',
        unit TEXT,
        location TEXT,
        jurisdiction TEXT,
        valid_from TEXT,
        valid_until TEXT,
        boundary_uncertainty INTEGER NOT NULL DEFAULT 1,
        supporting_revision_ids_json TEXT NOT NULL DEFAULT '[]',
        contradicting_revision_ids_json TEXT NOT NULL DEFAULT '[]',
        superseded_by_state_id TEXT,
        retrieved_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        confidence_note TEXT NOT NULL DEFAULT 'evidence_inferred'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS temporal_events (
        event_id TEXT PRIMARY KEY,
        entity TEXT NOT NULL,
        attribute TEXT NOT NULL,
        old_value_json TEXT,
        new_value_json TEXT,
        effective_date TEXT,
        effective_date_range_json TEXT NOT NULL DEFAULT '{}',
        detected_at TEXT NOT NULL,
        evidence_revision_id TEXT,
        quotation TEXT,
        event_type TEXT NOT NULL DEFAULT 'value_change',
        monitored_claim_id TEXT,
        claim_fingerprint TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS verdict_records (
        verdict_record_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        claim_fingerprint TEXT NOT NULL,
        canonical_verdict TEXT NOT NULL,
        legacy_verdict TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        rule_id TEXT,
        freshness_score REAL NOT NULL,
        evidence_quality REAL NOT NULL,
        verification_confidence REAL NOT NULL,
        freshness_risk_score REAL NOT NULL,
        correction_json TEXT NOT NULL DEFAULT '{}',
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS search_executions (
        execution_id TEXT PRIMARY KEY,
        session_id TEXT,
        claim_id TEXT,
        pass_name TEXT NOT NULL,
        query TEXT NOT NULL,
        provider TEXT NOT NULL,
        config_json TEXT NOT NULL DEFAULT '{}',
        duration_ms REAL NOT NULL DEFAULT 0.0,
        result_count INTEGER NOT NULL DEFAULT 0,
        failed_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        cache_status TEXT NOT NULL DEFAULT 'miss',
        estimated_credits REAL NOT NULL DEFAULT 0.0,
        measured_credits REAL,
        error TEXT,
        executed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS decision_traces (
        trace_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        claim_fingerprint TEXT NOT NULL,
        trace_json TEXT NOT NULL,
        engine_version TEXT NOT NULL,
        rule_version TEXT NOT NULL,
        policy_id TEXT,
        policy_version INTEGER,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS policy_versions (
        policy_version_id TEXT PRIMARY KEY,
        policy_id TEXT NOT NULL,
        owner_id TEXT,
        version_number INTEGER NOT NULL,
        config_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watchtower_history (
        history_id TEXT PRIMARY KEY,
        monitored_claim_id TEXT NOT NULL,
        owner_id TEXT,
        claim_fingerprint TEXT NOT NULL,
        previous_verdict TEXT,
        current_verdict TEXT,
        previous_canonical_verdict TEXT,
        current_canonical_verdict TEXT,
        transition_kind TEXT NOT NULL,
        source_revision_ids_json TEXT NOT NULL DEFAULT '[]',
        temporal_event_id TEXT,
        dependent_claims_flagged_json TEXT NOT NULL DEFAULT '[]',
        api_error TEXT,
        checked_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS verification_certificates (
        certificate_id TEXT PRIMARY KEY,
        verification_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL,
        owner_id TEXT,
        answer_hash TEXT NOT NULL,
        certificate_content_hash TEXT NOT NULL,
        hmac_signature TEXT,
        certificate_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vs_verif_id ON verification_sessions(verification_id)",
    "CREATE INDEX IF NOT EXISTS idx_vs_owner_created ON verification_sessions(owner_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ac_fp_created ON atomic_claims(claim_fingerprint, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ac_entity_attr ON atomic_claims(entity, attribute)",
    "CREATE INDEX IF NOT EXISTS idx_cd_source_target ON claim_dependencies(source_fingerprint, target_fingerprint)",
    "CREATE INDEX IF NOT EXISTS idx_cd_session ON claim_dependencies(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_sr_canonical_retrieved ON source_revisions(canonical_url, retrieved_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sr_content_hash ON source_revisions(content_hash)",
    "CREATE INDEX IF NOT EXISTS idx_ev_session_claim ON evidence_items(session_id, claim_id)",
    "CREATE INDEX IF NOT EXISTS idx_ev_rev ON evidence_items(revision_id)",
    "CREATE INDEX IF NOT EXISTS idx_vq_rev_claim ON validated_quotations(revision_id, claim_id)",
    "CREATE INDEX IF NOT EXISTS idx_ts_entity_attr ON temporal_states(entity, attribute, retrieved_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ts_state_key ON temporal_states(state_key)",
    "CREATE INDEX IF NOT EXISTS idx_te_entity_attr ON temporal_events(entity, attribute, detected_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_te_fp ON temporal_events(claim_fingerprint, detected_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_vr_session ON verdict_records(session_id, claim_id)",
    "CREATE INDEX IF NOT EXISTS idx_vr_fp ON verdict_records(claim_fingerprint, recorded_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_se_session ON search_executions(session_id, executed_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_se_claim ON search_executions(claim_id, executed_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_dt_fp ON decision_traces(claim_fingerprint, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_pv_policy ON policy_versions(policy_id, version_number DESC)",
    "CREATE INDEX IF NOT EXISTS idx_wh_claim ON watchtower_history(monitored_claim_id, checked_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_vc_verif_id ON verification_certificates(verification_id)",
)


class SQLiteV2Store:
    """Non-destructive SQLite storage backend for FreshGate 2.0 domain objects."""

    def __init__(self, db_path: str) -> None:
        self.db_path = os.path.abspath(db_path)
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterable[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA temp_store=MEMORY")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        with self._lock:
            with self._connect() as conn:
                jm = "TRUNCATE" if os.name == "nt" else "WAL"
                conn.execute(f"PRAGMA journal_mode={jm}")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=OFF")
                current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                for stmt in V2_DDL_STATEMENTS:
                    conn.execute(stmt)
                if current_version < V2_SCHEMA_VERSION:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO schema_migrations(version, applied_at, description, rollback_sql)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            V2_SCHEMA_VERSION,
                            time.time(),
                            "FreshGate 2.0 relational evidence, immutable source revisions, temporal truth graph, dependencies, traces, and certificates",
                            V2_ROLLBACK_SQL.strip(),
                        ),
                    )
                    conn.execute(f"PRAGMA user_version = {V2_SCHEMA_VERSION}")

    def migrate_status(self) -> Dict[str, Any]:
        with self._connect() as conn:
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            rows = [
                dict(r)
                for r in conn.execute("SELECT version, applied_at, description FROM schema_migrations ORDER BY version ASC").fetchall()
            ]
            tables = [
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
            ]
        return {"user_version": uv, "migrations": rows, "table_count": len(tables), "tables": tables}

    def save_source_revisions_batch(self, items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Persist multiple source revisions in one SQLite transaction."""
        if not items:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            with self._connect() as conn:
                for it in items:
                    orig_url = str(it.get("original_url") or "")
                    can_url = str(it.get("canonical_url") or orig_url)
                    now = it.get("retrieved_at") or utc_now_iso()
                    normalized_body = it.get("content_text") or ""
                    content_hash = hashlib.sha256(normalized_body.encode("utf-8", errors="replace")).hexdigest()
                    revision_id = f"rev-{hashlib.sha256(f'{can_url}|{content_hash}'.encode('utf-8')).hexdigest()[:24]}"
                    source_id = f"src-{hashlib.sha256(can_url.encode('utf-8')).hexdigest()[:20]}"
                    conn.execute(
                        """
                        INSERT INTO sources (
                            source_id, canonical_url, original_url, domain, title, publisher,
                            source_type, authority_score, authority_tier, independence_group_id,
                            first_seen_at, last_seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(canonical_url) DO UPDATE SET
                            last_seen_at = excluded.last_seen_at,
                            title = COALESCE(excluded.title, sources.title),
                            publisher = COALESCE(excluded.publisher, sources.publisher),
                            authority_score = MAX(sources.authority_score, excluded.authority_score),
                            independence_group_id = COALESCE(excluded.independence_group_id, sources.independence_group_id)
                        """,
                        (
                            source_id, can_url, orig_url, it.get("domain", ""), it.get("title"), it.get("publisher"),
                            it.get("source_type", "unknown"), float(it.get("authority_score") or 0.0),
                            it.get("authority_tier", "unknown"), it.get("independence_group_id"), now, now,
                        ),
                    )
                    existing = conn.execute(
                        "SELECT * FROM source_revisions WHERE canonical_url = ? AND content_hash = ?",
                        (can_url, content_hash),
                    ).fetchone()
                    if existing:
                        out[orig_url] = dict(existing)
                        continue
                    latest_row = conn.execute(
                        "SELECT revision_id FROM source_revisions WHERE canonical_url = ? ORDER BY retrieved_at DESC, rowid DESC LIMIT 1",
                        (can_url,),
                    ).fetchone()
                    parent_revision_id = latest_row["revision_id"] if latest_row else None
                    conn.execute(
                        """
                        INSERT INTO source_revisions (
                            revision_id, canonical_url, original_url, content_hash, parent_revision_id,
                            domain, title, content_text, content_length, extraction_method,
                            published_at, updated_at, retrieved_at, http_status, failed_reason, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            revision_id, can_url, orig_url, content_hash, parent_revision_id,
                            it.get("domain", ""), it.get("title"), normalized_body, len(normalized_body),
                            it.get("extraction_method", "snippet_only"), it.get("published_at"), it.get("updated_at"),
                            now, it.get("http_status"), it.get("failed_reason"), json.dumps(it.get("metadata") or {}, default=str),
                        ),
                    )
                    created = conn.execute(
                        "SELECT * FROM source_revisions WHERE revision_id = ?",
                        (revision_id,),
                    ).fetchone()
                    out[orig_url] = dict(created)
        return out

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
        """Store an immutable content-addressable source revision, linking parent revisions without overwriting."""
        now = retrieved_at or utc_now_iso()
        normalized_body = content_text or ""
        content_hash = hashlib.sha256(normalized_body.encode("utf-8", errors="replace")).hexdigest()
        revision_id = f"rev-{hashlib.sha256(f'{canonical_url}|{content_hash}'.encode('utf-8')).hexdigest()[:24]}"
        source_id = f"src-{hashlib.sha256(canonical_url.encode('utf-8')).hexdigest()[:20]}"

        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sources (
                        source_id, canonical_url, original_url, domain, title, publisher,
                        source_type, authority_score, authority_tier, independence_group_id,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(canonical_url) DO UPDATE SET
                        last_seen_at = excluded.last_seen_at,
                        title = COALESCE(excluded.title, sources.title),
                        publisher = COALESCE(excluded.publisher, sources.publisher),
                        authority_score = MAX(sources.authority_score, excluded.authority_score),
                        independence_group_id = COALESCE(excluded.independence_group_id, sources.independence_group_id)
                    """,
                    (
                        source_id,
                        canonical_url,
                        original_url,
                        domain,
                        title,
                        publisher,
                        source_type,
                        float(authority_score),
                        authority_tier,
                        independence_group_id,
                        now,
                        now,
                    ),
                )
                existing = conn.execute(
                    "SELECT * FROM source_revisions WHERE canonical_url = ? AND content_hash = ?",
                    (canonical_url, content_hash),
                ).fetchone()
                if existing:
                    return dict(existing)

                latest_row = conn.execute(
                    """
                    SELECT revision_id FROM source_revisions
                    WHERE canonical_url = ?
                    ORDER BY retrieved_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (canonical_url,),
                ).fetchone()
                parent_revision_id = latest_row["revision_id"] if latest_row else None

                conn.execute(
                    """
                    INSERT INTO source_revisions (
                        revision_id, canonical_url, original_url, content_hash, parent_revision_id,
                        domain, title, content_text, content_length, extraction_method,
                        published_at, updated_at, retrieved_at, http_status, failed_reason, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        revision_id,
                        canonical_url,
                        original_url,
                        content_hash,
                        parent_revision_id,
                        domain,
                        title,
                        normalized_body,
                        len(normalized_body),
                        extraction_method,
                        published_at,
                        updated_at,
                        now,
                        http_status,
                        failed_reason,
                        json.dumps(metadata or {}, default=str),
                    ),
                )
                created = conn.execute(
                    "SELECT * FROM source_revisions WHERE revision_id = ?",
                    (revision_id,),
                ).fetchone()
                return dict(created)

    def get_source_revisions(self, canonical_url: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM source_revisions
                WHERE canonical_url = ?
                ORDER BY retrieved_at DESC, rowid DESC
                LIMIT ?
                """,
                (canonical_url, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_revision_by_id(self, revision_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_revisions WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            return dict(row) if row else None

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
        now = retrieved_at or utc_now_iso()
        norm_entity = (entity or "unknown").strip().lower()
        norm_attr = (attribute or "general").strip().lower()
        norm_val_key = json.dumps(value_normalized or value_raw, sort_keys=True, default=str)
        state_key = hashlib.sha256(
            f"{norm_entity}|{norm_attr}|{norm_val_key}|{location or ''}|{jurisdiction or ''}".encode("utf-8")
        ).hexdigest()[:24]
        state_id = f"tst-{state_key}"

        with self._lock:
            with self._connect() as conn:
                existing = conn.execute("SELECT * FROM temporal_states WHERE state_id = ?", (state_id,)).fetchone()
                if existing:
                    sup_ids = list(dict.fromkeys(json.loads(existing["supporting_revision_ids_json"]) + (supporting_revision_ids or [])))
                    con_ids = list(dict.fromkeys(json.loads(existing["contradicting_revision_ids_json"]) + (contradicting_revision_ids or [])))
                    conn.execute(
                        """
                        UPDATE temporal_states
                        SET valid_from = COALESCE(valid_from, ?),
                            valid_until = COALESCE(?, valid_until),
                            boundary_uncertainty = MIN(boundary_uncertainty, ?),
                            supporting_revision_ids_json = ?,
                            contradicting_revision_ids_json = ?,
                            updated_at = ?
                        WHERE state_id = ?
                        """,
                        (
                            valid_from,
                            valid_until,
                            1 if boundary_uncertainty else 0,
                            json.dumps(sup_ids),
                            json.dumps(con_ids),
                            now,
                            state_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO temporal_states (
                            state_id, entity, attribute, state_key, value_raw, value_normalized_json,
                            unit, location, jurisdiction, valid_from, valid_until, boundary_uncertainty,
                            supporting_revision_ids_json, contradicting_revision_ids_json,
                            superseded_by_state_id, retrieved_at, updated_at, confidence_note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            state_id,
                            norm_entity,
                            norm_attr,
                            state_key,
                            value_raw,
                            json.dumps(value_normalized or {}, default=str),
                            unit,
                            location,
                            jurisdiction,
                            valid_from,
                            valid_until,
                            1 if boundary_uncertainty else 0,
                            json.dumps(supporting_revision_ids or []),
                            json.dumps(contradicting_revision_ids or []),
                            now,
                            now,
                            confidence_note,
                        ),
                    )
                row = conn.execute("SELECT * FROM temporal_states WHERE state_id = ?", (state_id,)).fetchone()
                return dict(row)

    def link_superseded_state(self, old_state_id: str, new_state_id: str, effective_until: Optional[str] = None) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE temporal_states
                    SET superseded_by_state_id = ?,
                        valid_until = COALESCE(valid_until, ?),
                        updated_at = ?
                    WHERE state_id = ?
                    """,
                    (new_state_id, effective_until, utc_now_iso(), old_state_id),
                )

    def record_temporal_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id = event.get("event_id") or f"tev-{uuid.uuid4().hex[:16]}"
        now = event.get("detected_at") or utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO temporal_events (
                        event_id, entity, attribute, old_value_json, new_value_json,
                        effective_date, effective_date_range_json, detected_at,
                        evidence_revision_id, quotation, event_type,
                        monitored_claim_id, claim_fingerprint, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        (event.get("entity") or "unknown").lower(),
                        (event.get("attribute") or "general").lower(),
                        json.dumps(event.get("old_value"), default=str),
                        json.dumps(event.get("new_value"), default=str),
                        event.get("effective_date"),
                        json.dumps(event.get("effective_date_range") or {}, default=str),
                        now,
                        event.get("evidence_revision_id"),
                        event.get("quotation"),
                        event.get("event_type") or "value_change",
                        event.get("monitored_claim_id"),
                        event.get("claim_fingerprint"),
                        json.dumps(event.get("metadata") or {}, default=str),
                    ),
                )
                row = conn.execute("SELECT * FROM temporal_events WHERE event_id = ?", (event_id,)).fetchone()
                return dict(row)

    def query_temporal_history(self, entity: str, attribute: Optional[str] = None) -> Dict[str, Any]:
        norm_entity = (entity or "").strip().lower()
        with self._connect() as conn:
            if attribute:
                norm_attr = attribute.strip().lower()
                states = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM temporal_states WHERE entity = ? AND attribute = ? ORDER BY retrieved_at ASC",
                        (norm_entity, norm_attr),
                    ).fetchall()
                ]
                events = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM temporal_events WHERE entity = ? AND attribute = ? ORDER BY detected_at ASC",
                        (norm_entity, norm_attr),
                    ).fetchall()
                ]
            else:
                states = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM temporal_states WHERE entity = ? ORDER BY retrieved_at ASC",
                        (norm_entity,),
                    ).fetchall()
                ]
                events = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM temporal_events WHERE entity = ? ORDER BY detected_at ASC",
                        (norm_entity,),
                    ).fetchall()
                ]
        return {"entity": norm_entity, "attribute": attribute, "states": states, "events": events}

    def list_recent_temporal_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM temporal_events ORDER BY detected_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_verification_session(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO verification_sessions (
                        session_id, verification_id, owner_id, answer_text, answer_hash,
                        answer_generated_at, verification_mode, repair_mode, corrected_answer,
                        policy_id, policy_version, engine_version, rule_version, status,
                        avg_freshness_score, created_at, completed_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["session_id"],
                        payload["verification_id"],
                        payload.get("owner_id"),
                        payload.get("answer_text", ""),
                        payload.get("answer_hash", ""),
                        payload.get("answer_generated_at"),
                        payload.get("verification_mode", "standard"),
                        payload.get("repair_mode", "detection_only"),
                        payload.get("corrected_answer"),
                        payload.get("policy_id"),
                        payload.get("policy_version"),
                        payload.get("engine_version", "freshgate-2.0.0"),
                        payload.get("rule_version", "rules-2.0.0"),
                        payload.get("status", "verified"),
                        payload.get("avg_freshness_score"),
                        payload.get("created_at") or utc_now_iso(),
                        payload.get("completed_at") or utc_now_iso(),
                        json.dumps(payload.get("metadata") or {}, default=str),
                    ),
                )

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
        now = utc_now_iso()
        claim_record_id = f"clm-{uuid.uuid4().hex[:16]}"
        claim_id = str(claim.get("id") or "c1")
        claim_fp = str(claim.get("claim_fingerprint") or canonical_json_hash(claim.get("text", ""))[:32])
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO atomic_claims (
                        claim_record_id, session_id, claim_id, claim_fingerprint,
                        original_statement, normalized_statement, claim_type, entity, attribute,
                        claimed_value_json, unit, location, jurisdiction, product_version,
                        explicit_temporal_refs_json, answer_generated_at, volatility_class,
                        verification_priority, verifiability_status, requires_review, review_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        claim_record_id,
                        session_id,
                        claim_id,
                        claim_fp,
                        claim.get("text", ""),
                        claim.get("normalized_text") or claim.get("text", ""),
                        claim.get("type", "general"),
                        claim.get("entity"),
                        claim.get("attribute"),
                        json.dumps(claim.get("claimed_value"), default=str),
                        claim.get("unit"),
                        claim.get("location"),
                        claim.get("jurisdiction"),
                        claim.get("product_version"),
                        json.dumps(claim.get("explicit_temporal_refs") or [], default=str),
                        claim.get("answer_generated_at"),
                        claim.get("volatility_class") or "moderately_volatile",
                        int(claim.get("verification_priority") or 50),
                        claim.get("verifiability_status") or "factual",
                        1 if claim.get("requires_review") else 0,
                        claim.get("review_reason"),
                        now,
                    ),
                )
                for ev in evidence_items:
                    ev_id = str(ev.get("evidence_id") or f"ev-{uuid.uuid4().hex[:16]}")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO evidence_items (
                            evidence_id, session_id, claim_id, source_id, revision_id,
                            canonical_url, original_url, domain, publisher, source_type,
                            published_at, updated_at, retrieved_at, effective_at,
                            temporal_interval_json, quotation, quotation_offsets_json,
                            quote_validation_status, content_hash, stance, authority_score,
                            temporal_relevance, extraction_status, independence_group_id,
                            evidence_quality, rejection_reason, unknown_fields_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev_id,
                            session_id,
                            claim_id,
                            ev.get("source_id"),
                            ev.get("source_revision_id"),
                            ev.get("canonical_url") or ev.get("original_url", ""),
                            ev.get("original_url", ""),
                            ev.get("domain", ""),
                            ev.get("publisher"),
                            ev.get("source_type", "unknown"),
                            ev.get("published_at"),
                            ev.get("updated_at"),
                            ev.get("retrieved_at") or now,
                            ev.get("effective_at"),
                            json.dumps(ev.get("temporal_interval") or {}, default=str),
                            ev.get("quotation"),
                            json.dumps(ev.get("quotation_offsets") or {}, default=str),
                            ev.get("quote_validation_status", "unvalidated_no_content"),
                            ev.get("content_hash"),
                            ev.get("stance", "contextual"),
                            float(ev.get("authority_score") or 0.0),
                            float(ev.get("temporal_relevance") or 0.5),
                            ev.get("extraction_status", "metadata_only"),
                            ev.get("independence_group_id"),
                            float(ev.get("evidence_quality") or 0.0),
                            ev.get("rejection_reason"),
                            json.dumps(ev.get("unknown_fields") or [], default=str),
                            now,
                        ),
                    )
                    if ev.get("quotation"):
                        q_offsets = ev.get("quotation_offsets") or {}
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO validated_quotations (
                                quotation_id, evidence_id, revision_id, claim_id,
                                quotation_text, char_start, char_end, normalization_method,
                                validation_status, matched_excerpt, validated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"q-{uuid.uuid4().hex[:16]}",
                                ev_id,
                                ev.get("source_revision_id"),
                                claim_id,
                                ev.get("quotation"),
                                q_offsets.get("start"),
                                q_offsets.get("end"),
                                q_offsets.get("normalization", "none"),
                                ev.get("quote_validation_status", "unvalidated_no_content"),
                                ev.get("matched_excerpt"),
                                now,
                            ),
                        )

                for se in search_executions:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO search_executions (
                            execution_id, session_id, claim_id, pass_name, query, provider,
                            config_json, duration_ms, result_count, failed_count, status,
                            cache_status, estimated_credits, measured_credits, error, executed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(se.get("execution_id") or f"sx-{uuid.uuid4().hex[:16]}"),
                            session_id,
                            claim_id,
                            se.get("pass_name", "pass_1_discovery"),
                            se.get("query", ""),
                            se.get("provider", "tavily_search"),
                            json.dumps(se.get("config") or {}, default=str),
                            float(se.get("duration_ms") or 0.0),
                            int(se.get("result_count") or 0),
                            int(se.get("failed_count") or 0),
                            se.get("status", "ok"),
                            se.get("cache_status", "miss"),
                            float(se.get("estimated_credits") or 0.0),
                            se.get("measured_credits"),
                            se.get("error"),
                            se.get("executed_at") or now,
                        ),
                    )

                conn.execute(
                    """
                    INSERT OR REPLACE INTO verdict_records (
                        verdict_record_id, session_id, claim_id, claim_fingerprint,
                        canonical_verdict, legacy_verdict, reason_code, rule_id,
                        freshness_score, evidence_quality, verification_confidence,
                        freshness_risk_score, correction_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"vrd-{uuid.uuid4().hex[:16]}",
                        session_id,
                        claim_id,
                        claim_fp,
                        claim.get("canonical_verdict") or "UNVERIFIABLE",
                        claim.get("verdict") or "unverifiable",
                        claim.get("reason_code") or "UNKNOWN",
                        claim.get("rule_id"),
                        float(claim.get("score") if claim.get("score") is not None else 50.0),
                        float(claim.get("evidence_quality") if claim.get("evidence_quality") is not None else 0.0),
                        float(claim.get("confidence") if claim.get("confidence") is not None else 0.0),
                        float((claim.get("freshness_risk") or {}).get("risk_score", 0.5)),
                        json.dumps(claim.get("repair") or {}, default=str),
                        now,
                    ),
                )

                if decision_trace:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO decision_traces (
                            trace_id, session_id, claim_id, claim_fingerprint, trace_json,
                            engine_version, rule_version, policy_id, policy_version, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(decision_trace.get("trace_id") or f"trc-{uuid.uuid4().hex[:16]}"),
                            session_id,
                            claim_id,
                            claim_fp,
                            json.dumps(decision_trace, default=str),
                            decision_trace.get("engine_version", "freshgate-2.0.0"),
                            decision_trace.get("rule_version", "rules-2.0.0"),
                            policy_id,
                            policy_version,
                            now,
                        ),
                    )

    def save_dependencies(self, session_id: str, edges: List[Dict[str, Any]]) -> None:
        if not edges:
            return
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                for edge in edges:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO claim_dependencies (
                            edge_id, session_id, source_claim_id, target_claim_id,
                            source_fingerprint, target_fingerprint, dependency_type,
                            rationale, confidence, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(edge.get("edge_id") or f"dep-{uuid.uuid4().hex[:16]}"),
                            session_id,
                            edge["source_claim_id"],
                            edge["target_claim_id"],
                            edge.get("source_fingerprint", edge["source_claim_id"]),
                            edge.get("target_fingerprint", edge["target_claim_id"]),
                            edge.get("dependency_type", "premise"),
                            edge.get("rationale", ""),
                            float(edge.get("confidence", 0.7)),
                            now,
                        ),
                    )

    def get_dependent_fingerprints(self, source_fingerprint: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT target_fingerprint, dependency_type, rationale
                FROM claim_dependencies
                WHERE source_fingerprint = ?
                """,
                (source_fingerprint,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_policy_version(self, *, policy_id: str, owner_id: Optional[str], config: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(version_number), 0) AS max_ver FROM policy_versions WHERE policy_id = ?",
                    (policy_id,),
                ).fetchone()
                next_ver = int(row["max_ver"]) + 1
                pv_id = f"pv-{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO policy_versions (policy_version_id, policy_id, owner_id, version_number, config_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (pv_id, policy_id, owner_id, next_ver, json.dumps(config, default=str), now),
                )
                return {"policy_version_id": pv_id, "policy_id": policy_id, "version_number": next_ver, "created_at": now}

    def save_watchtower_history(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO watchtower_history (
                        history_id, monitored_claim_id, owner_id, claim_fingerprint,
                        previous_verdict, current_verdict, previous_canonical_verdict,
                        current_canonical_verdict, transition_kind, source_revision_ids_json,
                        temporal_event_id, dependent_claims_flagged_json, api_error,
                        checked_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.get("history_id") or f"wh-{uuid.uuid4().hex[:16]}",
                        entry["monitored_claim_id"],
                        entry.get("owner_id"),
                        entry.get("claim_fingerprint", ""),
                        entry.get("previous_verdict"),
                        entry.get("current_verdict"),
                        entry.get("previous_canonical_verdict"),
                        entry.get("current_canonical_verdict"),
                        entry.get("transition_kind", "unchanged"),
                        json.dumps(entry.get("source_revision_ids") or []),
                        entry.get("temporal_event_id"),
                        json.dumps(entry.get("dependent_claims_flagged") or []),
                        entry.get("api_error"),
                        entry.get("checked_at") or utc_now_iso(),
                        json.dumps(entry.get("metadata") or {}, default=str),
                    ),
                )

    def save_certificate(self, certificate: Dict[str, Any], *, session_id: str, owner_id: Optional[str] = None) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO verification_certificates (
                        certificate_id, verification_id, session_id, owner_id,
                        answer_hash, certificate_content_hash, hmac_signature,
                        certificate_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        certificate["certificate_id"],
                        certificate["verification_id"],
                        session_id,
                        owner_id,
                        certificate["answer_hash"],
                        certificate["certificate_content_hash"],
                        certificate.get("hmac_signature"),
                        json.dumps(certificate, sort_keys=True, default=str),
                        certificate.get("verification_timestamp") or utc_now_iso(),
                    ),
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
        external_conn: Optional[sqlite3.Connection] = None,
    ) -> None:
        """Persist session, claims, evidence, traces, dependencies, and certificate in ONE SQLite transaction."""
        session_id = session_payload["session_id"]
        now = utc_now_iso()
        lock_ctx = nullcontext() if external_conn is not None else self._lock
        conn_ctx = nullcontext(external_conn) if external_conn is not None else self._connect()
        with lock_ctx:
            with conn_ctx as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO verification_sessions (
                        session_id, verification_id, owner_id, answer_text, answer_hash,
                        answer_generated_at, verification_mode, repair_mode, corrected_answer,
                        policy_id, policy_version, engine_version, rule_version, status,
                        avg_freshness_score, created_at, completed_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        session_payload["verification_id"],
                        session_payload.get("owner_id"),
                        session_payload.get("answer_text", ""),
                        session_payload.get("answer_hash", ""),
                        session_payload.get("answer_generated_at"),
                        session_payload.get("verification_mode", "standard"),
                        session_payload.get("repair_mode", "detection_only"),
                        session_payload.get("corrected_answer"),
                        session_payload.get("policy_id"),
                        session_payload.get("policy_version"),
                        session_payload.get("engine_version", "freshgate-2.0.0"),
                        session_payload.get("rule_version", "rules-2.0.0"),
                        session_payload.get("status", "verified"),
                        session_payload.get("avg_freshness_score"),
                        session_payload.get("created_at") or now,
                        session_payload.get("completed_at") or now,
                        json.dumps(session_payload.get("metadata") or {}, default=str),
                    ),
                )
                if not lightweight:
                    for c in claims:
                        cid = str(c.get("id") or "c1")
                        fp = str(c.get("claim_fingerprint") or canonical_json_hash(c.get("text", ""))[:32])
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO verdict_records (
                                verdict_record_id, session_id, claim_id, claim_fingerprint,
                                canonical_verdict, legacy_verdict, reason_code, rule_id,
                                freshness_score, evidence_quality, verification_confidence,
                                freshness_risk_score, correction_json, recorded_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"vrd-{uuid.uuid4().hex[:16]}",
                                session_id,
                                cid,
                                fp,
                                c.get("canonical_verdict") or "UNVERIFIABLE",
                                c.get("verdict") or "unverifiable",
                                c.get("reason_code") or "UNKNOWN",
                                c.get("rule_id"),
                                float(c.get("score") if c.get("score") is not None else 50.0),
                                float(c.get("evidence_quality") if c.get("evidence_quality") is not None else 0.0),
                                float(c.get("confidence") if c.get("confidence") is not None else 0.0),
                                float((c.get("freshness_risk") or {}).get("risk_score", 0.5)),
                                json.dumps(c.get("repair") or {}, default=str),
                                now,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO atomic_claims (
                                claim_record_id, session_id, claim_id, claim_fingerprint,
                                original_statement, normalized_statement, claim_type, entity, attribute,
                                claimed_value_json, unit, location, jurisdiction, product_version,
                                explicit_temporal_refs_json, answer_generated_at, volatility_class,
                                verification_priority, verifiability_status, requires_review, review_reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"clm-{uuid.uuid4().hex[:16]}",
                                session_id,
                                cid,
                                fp,
                                c.get("text", ""),
                                c.get("normalized_text") or c.get("text", ""),
                                c.get("type", "general"),
                                c.get("entity"),
                                c.get("attribute"),
                                json.dumps(c.get("claimed_value"), default=str),
                                c.get("unit"),
                                c.get("location"),
                                c.get("jurisdiction"),
                                c.get("product_version"),
                                json.dumps(c.get("explicit_temporal_refs") or [], default=str),
                                c.get("answer_generated_at"),
                                c.get("volatility_class") or "moderately_volatile",
                                int(c.get("verification_priority") or 50),
                                c.get("verifiability_status") or "factual",
                                1 if c.get("requires_review") else 0,
                                c.get("review_reason"),
                                now,
                            ),
                        )
                        for ev in c.get("evidence_items") or []:
                            ev_id = str(ev.get("evidence_id") or f"ev-{uuid.uuid4().hex[:16]}")
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO evidence_items (
                                    evidence_id, session_id, claim_id, source_id, revision_id,
                                    canonical_url, original_url, domain, publisher, source_type,
                                    published_at, updated_at, retrieved_at, effective_at,
                                    temporal_interval_json, quotation, quotation_offsets_json,
                                    quote_validation_status, content_hash, stance, authority_score,
                                    temporal_relevance, extraction_status, independence_group_id,
                                    evidence_quality, rejection_reason, unknown_fields_json, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    ev_id,
                                    session_id,
                                    cid,
                                    ev.get("source_id"),
                                    ev.get("source_revision_id"),
                                    ev.get("canonical_url") or ev.get("original_url", ""),
                                    ev.get("original_url", ""),
                                    ev.get("domain", ""),
                                    ev.get("publisher"),
                                    ev.get("source_type", "unknown"),
                                    ev.get("published_at"),
                                    ev.get("updated_at"),
                                    ev.get("retrieved_at") or now,
                                    ev.get("effective_at"),
                                    json.dumps(ev.get("temporal_interval") or {}, default=str),
                                    ev.get("quotation"),
                                    json.dumps(ev.get("quotation_offsets") or {}, default=str),
                                    ev.get("quote_validation_status", "unvalidated_no_content"),
                                    ev.get("content_hash"),
                                    ev.get("stance", "contextual"),
                                    float(ev.get("authority_score") or 0.0),
                                    float(ev.get("temporal_relevance") or 0.5),
                                    ev.get("extraction_status", "metadata_only"),
                                    ev.get("independence_group_id"),
                                    float(ev.get("evidence_quality") or 0.0),
                                    ev.get("rejection_reason"),
                                    json.dumps(ev.get("unknown_fields") or [], default=str),
                                    now,
                                ),
                            )
                        for sx in c.get("search_executions") or []:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO search_executions (
                                    execution_id, session_id, claim_id, pass_name, query, provider,
                                    config_json, duration_ms, result_count, failed_count, status,
                                    cache_status, estimated_credits, measured_credits, error, executed_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    str(sx.get("execution_id") or f"sx-{uuid.uuid4().hex[:16]}"),
                                    session_id,
                                    cid,
                                    sx.get("pass_name", "pass_1_discovery"),
                                    sx.get("query", ""),
                                    sx.get("provider", "tavily_search"),
                                    json.dumps(sx.get("config") or {}, default=str),
                                    float(sx.get("duration_ms") or 0.0),
                                    int(sx.get("result_count") or 0),
                                    int(sx.get("failed_count") or 0),
                                    sx.get("status", "ok"),
                                    sx.get("cache_status", "miss"),
                                    float(sx.get("estimated_credits") or 0.0),
                                    sx.get("measured_credits"),
                                    sx.get("error"),
                                    sx.get("executed_at") or now,
                                ),
                            )
                        if c.get("decision_trace"):
                            dt = c["decision_trace"]
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO decision_traces (
                                    trace_id, session_id, claim_id, claim_fingerprint, trace_json,
                                    engine_version, rule_version, policy_id, policy_version, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    str(dt.get("trace_id") or f"trc-{uuid.uuid4().hex[:16]}"),
                                    session_id,
                                    cid,
                                    fp,
                                    json.dumps(dt, default=str),
                                    dt.get("engine_version", "freshgate-2.0.0"),
                                    dt.get("rule_version", "rules-2.0.0"),
                                    policy_id,
                                    policy_version,
                                    now,
                                ),
                            )
                for edge in dep_edges:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO claim_dependencies (
                            edge_id, session_id, source_claim_id, target_claim_id,
                            source_fingerprint, target_fingerprint, dependency_type,
                            rationale, confidence, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(edge.get("edge_id") or f"dep-{uuid.uuid4().hex[:16]}"),
                            session_id,
                            edge["source_claim_id"],
                            edge["target_claim_id"],
                            edge.get("source_fingerprint", edge["source_claim_id"]),
                            edge.get("target_fingerprint", edge["target_claim_id"]),
                            edge.get("dependency_type", "premise"),
                            edge.get("rationale", ""),
                            float(edge.get("confidence", 0.7)),
                            now,
                        ),
                    )
                if not lightweight:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO verification_certificates (
                            certificate_id, verification_id, session_id, owner_id,
                            answer_hash, certificate_content_hash, hmac_signature,
                            certificate_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            certificate["certificate_id"],
                            certificate["verification_id"],
                            session_id,
                            owner_id,
                            certificate["answer_hash"],
                            certificate["certificate_content_hash"],
                            certificate.get("hmac_signature"),
                            json.dumps(certificate, default=str),
                            certificate.get("verification_timestamp") or now,
                        ),
                    )
                else:
                    compact_cert = {
                        "certificate_id": certificate["certificate_id"],
                        "verification_id": certificate["verification_id"],
                        "answer_hash": certificate["answer_hash"],
                        "certificate_content_hash": certificate["certificate_content_hash"],
                        "hmac_signature": certificate.get("hmac_signature"),
                        "signature_algorithm": certificate.get("signature_algorithm", "sha256-content-hash"),
                        "verification_timestamp": certificate.get("verification_timestamp") or now,
                        "engine_version": certificate.get("engine_version"),
                        "rule_version": certificate.get("rule_version"),
                        "claim_verdicts": certificate.get("claim_verdicts", []),
                        "evidence_references": certificate.get("evidence_references", []),
                        "source_revision_hashes": certificate.get("source_revision_hashes", []),
                        "freshness_scores": certificate.get("freshness_scores", {}),
                        "correction_status": certificate.get("correction_status", "none"),
                        "integrity_statement": certificate.get("integrity_statement"),
                    }
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO verification_certificates (
                            certificate_id, verification_id, session_id, owner_id,
                            answer_hash, certificate_content_hash, hmac_signature,
                            certificate_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            compact_cert["certificate_id"],
                            compact_cert["verification_id"],
                            session_id,
                            owner_id,
                            compact_cert["answer_hash"],
                            compact_cert["certificate_content_hash"],
                            compact_cert.get("hmac_signature"),
                            json.dumps(compact_cert, default=str),
                            compact_cert["verification_timestamp"],
                        ),
                    )

    def get_certificate(self, verification_id: str, owner_id: Optional[str] = None, *, allow_all: bool = False) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            if allow_all:
                row = conn.execute(
                    "SELECT certificate_json FROM verification_certificates WHERE verification_id = ?",
                    (verification_id,),
                ).fetchone()
            elif owner_id:
                row = conn.execute(
                    "SELECT certificate_json FROM verification_certificates WHERE verification_id = ? AND (owner_id = ? OR owner_id IS NULL)",
                    (verification_id, owner_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT certificate_json FROM verification_certificates WHERE verification_id = ? AND owner_id IS NULL",
                    (verification_id,),
                ).fetchone()
            if not row:
                return None
            return json.loads(row["certificate_json"])

    def get_replay_artifacts(self, verification_id: Optional[str] = None, claim_fingerprint: Optional[str] = None, owner_id: Optional[str] = None, *, allow_all: bool = False) -> Dict[str, Any]:
        with self._connect() as conn:
            session = None
            owner_sql = "" if allow_all else (" AND (vs.owner_id = ? OR vs.owner_id IS NULL)" if owner_id else " AND vs.owner_id IS NULL")
            owner_params = (owner_id,) if (not allow_all and owner_id) else ()
            if verification_id:
                row = conn.execute(
                    f"SELECT * FROM verification_sessions vs WHERE verification_id = ?{owner_sql} ORDER BY created_at DESC LIMIT 1",
                    (verification_id, *owner_params),
                ).fetchone()
                session = dict(row) if row else None
            elif claim_fingerprint:
                row = conn.execute(
                    f"""
                    SELECT vs.* FROM verification_sessions vs
                    JOIN atomic_claims ac ON ac.session_id = vs.session_id
                    WHERE ac.claim_fingerprint = ?{owner_sql}
                    ORDER BY vs.created_at DESC LIMIT 1
                    """,
                    (claim_fingerprint, *owner_params),
                ).fetchone()
                session = dict(row) if row else None

            if not session:
                return {"found": False, "historical_complete": False, "session": None, "traces": [], "search_executions": [], "evidence": [], "revisions": []}

            sid = session["session_id"]
            traces = [json.loads(r["trace_json"]) for r in conn.execute("SELECT trace_json FROM decision_traces WHERE session_id = ?", (sid,)).fetchall()]
            searches = [dict(r) for r in conn.execute("SELECT * FROM search_executions WHERE session_id = ?", (sid,)).fetchall()]
            evidence = [dict(r) for r in conn.execute("SELECT * FROM evidence_items WHERE session_id = ?", (sid,)).fetchall()]
            rev_ids = [ev["revision_id"] for ev in evidence if ev.get("revision_id")]
            revisions = []
            for rid in dict.fromkeys(rev_ids):
                rrow = conn.execute("SELECT * FROM source_revisions WHERE revision_id = ?", (rid,)).fetchone()
                if rrow:
                    revisions.append(dict(rrow))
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
        with self._connect() as conn:
            owner_clause = "WHERE (owner_id = ? OR owner_id IS NULL)" if owner_id else ""
            params = (owner_id,) if owner_id else ()
            sessions_total = conn.execute(f"SELECT COUNT(*) FROM verification_sessions {owner_clause}", params).fetchone()[0]
            verdict_rows = conn.execute(
                """
                SELECT vr.canonical_verdict, COUNT(*) AS cnt
                FROM verdict_records vr
                JOIN verification_sessions vs ON vs.session_id = vr.session_id
                """ + ("WHERE (vs.owner_id = ? OR vs.owner_id IS NULL) " if owner_id else "") + "GROUP BY vr.canonical_verdict",
                params,
            ).fetchall()
            counts = {r["canonical_verdict"]: r["cnt"] for r in verdict_rows}
            repaired_count = conn.execute(
                """
                SELECT COUNT(*) FROM verdict_records vr
                JOIN verification_sessions vs ON vs.session_id = vr.session_id
                WHERE vr.correction_json LIKE '%"correction_status": "repaired"%'
                """ + ("AND (vs.owner_id = ? OR vs.owner_id IS NULL)" if owner_id else ""),
                params,
            ).fetchone()[0]
            events_total = conn.execute("SELECT COUNT(*) FROM temporal_events").fetchone()[0]
            revisions_total = conn.execute("SELECT COUNT(*) FROM source_revisions").fetchone()[0]
            search_stats = conn.execute(
                """
                SELECT COUNT(*) AS calls,
                       SUM(CASE WHEN cache_status = 'hit' THEN 1 ELSE 0 END) AS cache_hits,
                       COALESCE(SUM(estimated_credits), 0.0) AS estimated_credits,
                       COALESCE(AVG(duration_ms), 0.0) AS avg_search_ms
                FROM search_executions
                """
            ).fetchone()
            calls = int(search_stats["calls"] or 0)
            hits = int(search_stats["cache_hits"] or 0)
            return {
                "answers_verified": int(sessions_total),
                "claims_verified": int(sum(counts.values())),
                "stale_claims_detected": int(counts.get("STALE", 0)),
                "originally_incorrect_claims_detected": int(counts.get("INCORRECT_AT_ORIGIN", 0)),
                "current_contradictions": int(counts.get("CONTRADICTED", 0)),
                "conflicting_claims": int(counts.get("CONFLICTING", 0)),
                "unverifiable_claims": int(counts.get("UNVERIFIABLE", 0)),
                "supported_claims": int(counts.get("SUPPORTED", 0)),
                "claims_automatically_repaired": int(repaired_count),
                "watchtower_change_events": int(events_total),
                "source_revisions": int(revisions_total),
                "tavily_requests": calls,
                "tavily_cache_hits": hits,
                "tavily_cache_hit_rate": round((hits / calls) * 100.0, 2) if calls else 0.0,
                "tavily_estimated_credits": round(float(search_stats["estimated_credits"] or 0.0), 3),
                "avg_search_latency_ms": round(float(search_stats["avg_search_ms"] or 0.0), 2),
                "verdict_breakdown": counts,
            }
