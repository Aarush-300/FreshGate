# FreshGate 2.0 Non-Destructive Database Migration Report (Schema v4)

## Overview

FreshGate 2.0 introduces **Schema Version 4** (`V2_SCHEMA_VERSION = 4`) in [core/persistence_v2.py](core/persistence_v2.py) alongside corresponding MongoDB indexes in [core/mongo.py](core/mongo.py) and [core/mongo_store_v2.py](core/mongo_store_v2.py). All migrations are **strictly additive and idempotent**: existing v1/v2/v3 tables (`policies`, `monitored_claims`, `verification_snapshots`, `watchtower_alerts`, `users`, `user_metadata`) remain untouched with zero record deletion.

---

## Schema Additions (SQLite v4 & MongoDB Collections)

| Table / Collection | Purpose | Immutability / Scoping |
| --- | --- | --- |
| `schema_migrations` | Version tracking & embedded rollback DDL (`version = 4`) | Audit metadata |
| `verification_sessions` | Top-level answer verification runs, `mode`, `repair_mode`, `corrected_answer` | Indexed by `verification_id`, `owner_id` |
| `atomic_claims` | Decomposed atomic claim tuples, `volatility_class`, `verifiability_status`, priority | Scoped by `session_id`, `claim_fingerprint` |
| `claim_dependencies` | Cycle-guarded inter-claim DAG edges (`prerequisite`, `conditional`, `aggregate`) | Indexed by `source_fingerprint`, `target_fingerprint` |
| `sources` | Canonical URL source registry & entity-aware authority ratings | `UNIQUE(canonical_url)` |
| `source_revisions` | Content-addressable web snapshots linked via `parent_revision_id` | **SQLite Triggers block UPDATE & DELETE** |
| `evidence_items` | Quote-validated evidence tuples, char offsets, stance, quality, independence group | Foreign key references to `session_id` / `revision_id` |
| `validated_quotations` | Detailed substring & normalization match metadata | Grounding audit |
| `temporal_states` | Entity/attribute normalized current/historical state entries | Indexed by `entity`, `attribute` |
| `temporal_events` | Effective-date value transition logs for the Temporal Truth Graph | Linked to `source_revision_id` |
| `verdict_records` | Deterministic `R0`–`R7` canonical + legacy verdict, `reason_code`, risk score | Scoped by `session_id`, `claim_fingerprint` |
| `search_executions` | Per-pass Tavily `/search` & `/extract` telemetry (`duration_ms`, credits, cache status) | Cost & observability telemetry |
| `decision_traces` | Serialized rule trace & applied rule evaluations (`rule_version`) | Scoped by `session_id`, `claim_fingerprint` |
| `policy_versions` | Versioned snapshots of Policy Studio 2.0 configs (`owner_id`, `version_number`) | Policy governance history |
| `watchtower_history` | Check history distinguishing `temporary_api_failure` vs `actual_factual_change` | Scoped by `monitored_claim_id`, `owner_id` |
| `verification_certificates` | Exportable SHA-256 content-hashed & HMAC-signed answer receipts | `UNIQUE(verification_id)`, strict `owner_id` isolation |

---

## Immutability Enforcement

SQLite schema v4 creates two database-level triggers on `source_revisions`:

- `source_revisions_no_update`: `RAISE(ABORT, 'source_revisions are immutable and cannot be updated')`
- `source_revisions_no_delete`: `RAISE(ABORT, 'source_revisions are immutable and cannot be deleted')`

Updating an existing URL stores a **new content-addressable row** (`rev-<sha256(canonical_url|content_hash)[:24]>`) chained via `parent_revision_id` to the previous revision.

---

## Live Verification of Non-Destructive Upgrade & Rollback

Verified via an isolated legacy DB migration check on a populated SQLite v2 store (`SQLiteFeatureStore` containing pre-existing policies and verification snapshots):

1. Applying `SQLiteV2Store(db_path)` upgraded `PRAGMA user_version` to `4` and created all `20` tables (`table_count = 20`) while keeping existing `policies` and `verification_snapshots` rows 100% readable and intact.
2. Attempting a direct SQL `UPDATE` on `source_revisions` raised `sqlite3.DatabaseError: source_revisions are immutable and cannot be updated`.
3. `V2_ROLLBACK_SQL` is recorded inside `schema_migrations.rollback_sql` for version `4` to drop only the additive FreshGate 2.0 tables and triggers while leaving legacy v1–v3 tables intact.
