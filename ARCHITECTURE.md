# FreshGate 2.0 Architecture

This document details the modular architecture, end-to-end verification lifecycle, storage topology (SQLite schema v4 + MongoDB parity), and platform integrations powering FreshGate 2.0.

---

## System Topology

```mermaid
flowchart TB
    subgraph Surfaces["Entry & Gateway Surfaces"]
        UI["React Dashboard (dashboard/src/App.tsx + FreshGateV2Panel.tsx)"]
        API["FastAPI App (server/app.py + server/routes/v2_intelligence.py)"]
        SDK["Python SDK (freshgate/__init__.py)"]
        CLI["Developer CLI (cli/main.py + cli/client.py)"]
        PXY["OpenAI Proxy (/v1/chat/completions, /proxy/v1/chat/completions)"]
        BIF["Bifrost Go Plugin (/api/plugin/verify)"]
    end

    subgraph Orchestrator["FreshGate 2.0 Core Engine"]
        PL["FreshGatePipeline (core/pipeline.py)"]
        EX["ClaimExtractor + Atomic Claims (core/extractor.py, core/atomic_claims.py)"]
        VL["Volatility Profiles (core/volatility.py)"]
        DG["Dependency Graph (core/dependency_graph.py)"]
        VO["ClaimVerifier Orchestrator (core/verifier_orchestrator.py)"]
        TV["6-Pass Tavily Engine (core/tavily_engine.py)"]
        SA["Source Authority & Dedup (core/source_authority.py)"]
        EV["Sanitizer & Quote Validator (core/evidence.py)"]
        TM["5-Clock Temporal Analyzer (core/temporal.py)"]
        TG["Temporal Truth Graph (core/temporal_graph.py)"]
        VE["Deterministic Settlement R0-R7 (core/verdict_engine.py)"]
        RP["Auto Repair + Re-Verification (core/repair.py)"]
        SC["Scorer & Freshness Risk (core/scoring_v2.py, core/risk.py)"]
        CT["Answer Certificate Generator (core/certificates.py)"]
    end

    subgraph Storage["Persistence & Caching Layer"]
        CC["Volatility-Aware SQLite / Redis Claim Cache (core/cache.py)"]
        FS["Legacy Feature Store v2 (core/persistence.py / core/mongo.py)"]
        V2DB["FreshGate 2.0 Store v4 (core/persistence_v2.py / core/mongo_store_v2.py)"]
    end

    UI --> API
    CLI --> API
    PXY --> PL
    BIF --> API
    API --> PL
    SDK --> PL
    PL --> EX
    PL --> DG
    PL --> CC
    PL --> VO
    VO --> TV
    VO --> SA
    VO --> EV
    VO --> TM
    VO --> TG
    VO --> VE
    VO --> CT
    PL --> RP
    PL --> SC
    PL --> FS
    PL --> V2DB
```

---

## Complete Request Lifecycle

1. **Ingress & Mode Resolution**: `POST /verify`, `POST /verify/upload`, `POST /api/plugin/verify`, proxy handlers, CLI, or SDK resolve `generated_at`, `mode` (`fast`, `standard`, `deep`, `adaptive`), `repair_mode`, and optional `PolicyConfig`.
2. **Atomic Decomposition & Normalization**: `ClaimExtractor.extract()` splits multi-clause sentences via `decompose_compound_clause()`, parses malformed LLM JSON arrays via `recover_malformed_claims_json()`, classifies verifiability (`classify_verifiability()`), assigns one of 5 volatility classes (`classify_volatility()`), and normalizes structured attributes (`entity`, `attribute`, `claimed_value`, `unit`, `location`, `jurisdiction`, `product_version`, `explicit_temporal_refs`).
3. **Inter-Claim Dependency Graph (`core/dependency_graph.py`)**: Extracts prerequisite/derived/conditional relationships as a cycle-guarded DAG and populates reverse dependency IDs on claims.
4. **R0 Short-Circuit & Triage**: Non-factual statements (`opinion`, `prediction`, `hypothetical`, `creative`, `subjective`) are routed to deterministic rule `R0` and marked `NOT_APPLICABLE` at zero Tavily cost. `triage_claims()` filters volatile candidates.
5. **Volatility-Aware Cache Lookup**: `SQLiteClaimCache` (with `mtime`-validated hot read mirror) or Redis checks structured keys scoped by category, jurisdiction, entity, `mode`, `generated_at`, and policy version—bypassed whenever `bypass_cache=True`.
6. **6-Pass Adaptive Tavily Retrieval (`core/tavily_engine.py`)**: On cache miss, executes bounded passes (`pass_1_discovery`, `pass_1b_recent_news` for leadership, `pass_2_official`, `pass_3_historical` around `generated_at`, `pass_4_counter_evidence`, `pass_5_extract`, `pass_6_sufficiency_followup`) with retry/backoff, `asyncio` request coalescing, and SSRF validation.
7. **Immutable Revisioning & Quotation Validation**: Full retrieved text and snippets are stored as SHA-256 content-addressable `source_revisions`. `sanitize_untrusted_web_text()` neutralizes indirect prompt injections inside `security_flags`. `validate_quotation()` checks proposed quotes verbatim/NFKC/markdown-folded against stored content, rejecting fabricated quotes and citation-only fragments (`[1]`).
8. **Authority, Syndication Deduplication & Temporal Reasoning**: `assess_source_authority()` evaluates entity/domain primary status and flags `press_wire` syndication. `assign_independence_groups()` clusters mirrors/reprints. `analyze_temporal_state()` separates `answer_generated_at`, `published_at`, `updated_at`, `retrieved_at`, and `effective_at`, updating the **Temporal Truth Graph**.
9. **Deterministic Settlement (`R0`–`R7`) & Scoring**: `settle_verdict_deterministic()` produces the canonical verdict (`SUPPORTED`, `STALE`, `INCORRECT_AT_ORIGIN`, `CONTRADICTED`, `CONFLICTING`, `UNVERIFIABLE`, `NOT_APPLICABLE`) plus `reason_code`, `rule_id`, and `AppliedRuleRecord` trace. `compute_freshness_dimensions_v2()` separates `freshness_score`, `evidence_quality`, and `verification_confidence` (labeled `"uncalibrated_heuristic"`).
10. **Cascading Review, Repair, Certificate & Atomic Storage**: `propagate_dependency_review()` marks dependent claims when root premises fail. `repair_answer()` generates corrected text & re-verifies against admissible evidence. `generate_answer_certificate()` creates a SHA-256/HMAC receipt. Legacy snapshots and V2 tables commit atomically in one shared SQLite transaction when using local SQLite, or dual-write to `MongoV2Store`.

---

## Persistence Schema Topology (SQLite v4 + MongoDB)

```mermaid
erDiagram
    verification_sessions ||--o{ atomic_claims : "contains"
    verification_sessions ||--o{ claim_dependencies : "tracks DAG"
    verification_sessions ||--o{ verdict_records : "settles"
    verification_sessions ||--o{ decision_traces : "audits"
    verification_sessions ||--|| verification_certificates : "certifies"
    sources ||--o{ source_revisions : "versions (immutable)"
    source_revisions ||--o{ evidence_items : "grounds"
    atomic_claims ||--o{ evidence_items : "evaluated by"
    atomic_claims ||--o{ search_executions : "retrieved by"
    temporal_states ||--o{ temporal_events : "records transitions"
```

- **Database Immutability Triggers**: `source_revisions_no_update` and `source_revisions_no_delete` enforce append-only web source snapshots at the SQLite layer.
- **Owner Isolation**: Certificates, verification sessions, watchtower history, and replay lookups accept strict `owner_id` filtering when multi-user mode (`FRESHGATE_STORE=mongo`) is enabled.
- **SQLite Lock & Performance Hygiene**: Per-operation SQLite handles close cleanly on Windows to prevent `WinError 32` temp-cleanup locks, using `TRUNCATE` journaling on Windows (`os.name == "nt"`) and `WAL` on POSIX, plus `mtime`-validated hot cache mirroring so warm evaluation completes under `< 20 ms` mean latency (`19.74 ms` observed standalone).
