# FreshGate 2.0 Implementation Plan & Delivery Record

This document tracks the 10-stage reconstruction of FreshGate into **FreshGate 2.0**, mapping architectural requirements to implemented modules, tests, benchmarks, and verification evidence.

---

## Execution Milestones

| Phase | Milestone | Key Modules & Artifacts | Status | Verification Evidence |
| --- | --- | --- | --- | --- |
| **1** | Codebase & Environment Audit | `pyproject.toml`, `.env`, `bench/run_bench.py`, baseline tests | Completed | Python `3.14.10`, Node/npm verified; baseline `go`/`docker` absence logged |
| **2** | Schemas V2 & Schema V4 Persistence | [schemas_v2.py](core/schemas_v2.py), [persistence_v2.py](core/persistence_v2.py), [mongo_store_v2.py](core/mongo_store_v2.py), [store_v2.py](core/store_v2.py), [models.py](core/models.py), [mongo.py](core/mongo.py) | Completed | `V2_SCHEMA_VERSION = 4`, 20 SQLite tables, immutable triggers tested |
| **3** | Atomic Claims, Value Normalizer, Volatility, Dependency Graph | [atomic_claims.py](core/atomic_claims.py), [extractor.py](core/extractor.py), [value_normalizer.py](core/value_normalizer.py), [volatility.py](core/volatility.py), [dependency_graph.py](core/dependency_graph.py) | Completed | Compound decomposition, malformed JSON recovery, scope traps, DAG cycle guard verified |
| **4** | Adaptive Multi-Pass Tavily `/search` + `/extract` & Evidence Grounding | [tavily_engine.py](core/tavily_engine.py), [source_authority.py](core/source_authority.py), [evidence.py](core/evidence.py) | Completed | Official REST payload alignment verified against Tavily docs; prompt injection & quote validation tests pass |
| **5** | 5-Clock Temporal Intelligence, Temporal Truth Graph & Deterministic Rules `R0`–`R7` | [temporal.py](core/temporal.py), [temporal_graph.py](core/temporal_graph.py), [verdict_engine.py](core/verdict_engine.py) | Completed | All 7 canonical verdicts & transition timelines tested |
| **6** | Scoring V2, Predictive Risk, Answer Repair, Certificates & Watchtower/Replay 2.0 | [scoring_v2.py](core/scoring_v2.py), [scorer.py](core/scorer.py), [risk.py](core/risk.py), [repair.py](core/repair.py), [trace.py](core/trace.py), [certificates.py](core/certificates.py), [watchtower_v2.py](core/watchtower_v2.py), [replay.py](core/replay.py) | Completed | Fixed legacy `agreement` bug; verified 5 repair modes & SHA-256/HMAC certificates |
| **7** | Orchestrator, FastAPI V2 Routes, Policies 2.0, SDK, CLI & React Dashboard | [verifier_orchestrator.py](core/verifier_orchestrator.py), [pipeline.py](core/pipeline.py), [verifier.py](core/verifier.py), [policy_models.py](core/policy_models.py), [policies.py](core/policies.py), [freshgate/](freshgate/__init__.py), [v2_intelligence.py](server/routes/v2_intelligence.py), [app.py](server/app.py), [cli/](cli/), [FreshGateV2Panel.tsx](dashboard/src/FreshGateV2Panel.tsx) | Completed | `pytest` (249 passed) + Vite production build (`dist/`, 1834 modules) verified |
| **8** | Warm Latency Optimization & Full Regression Elimination | [cache.py](core/cache.py), [persistence.py](core/persistence.py), [persistence_v2.py](core/persistence_v2.py), [pipeline.py](core/pipeline.py), [certificates.py](core/certificates.py) | Completed | `test_run_unit_evaluation_suite` `< 20 ms` warm latency restored; 249/249 offline tests pass |
| **9** | 3-Level Benchmark, 8-Arm Ablation, Reference Comparison, Live Verification & Demo | [generate_v2_dataset.py](bench/generate_v2_dataset.py), [run_v2_benchmark.py](bench/run_v2_benchmark.py), [run_v2_ablation.py](bench/run_v2_ablation.py), [compare_reference.py](bench/compare_reference.py), [demo_freshgate2.py](scripts/demo_freshgate2.py) | Completed | Dev (180) + Held-Out (160) + Live (`--live`) + 8 arms + 7 demo scenarios verified |
| **10** | 15 Engineering Deliverables, Migration Check, Server Probe & Hygiene | 15 root `.md` deliverables, [Dockerfile](Dockerfile) | Completed | Non-destructive schema v4 check, `/health` & `/health/ready` 200 OK, clean artifact state |

---

## Original FreshGate 2.0 Architectural Differentiators Implemented

1. **6-Pass Adaptive Tavily Orchestration**: Discovery -> Leadership News -> Official Docs -> Historical Window -> Counter-Evidence -> Extract (`/extract`) -> Sufficiency Follow-Up within strict cost budgets.
2. **Temporal Truth Graph**: Structured entity/attribute state transitions distinguishing `STALE` vs `INCORRECT_AT_ORIGIN` vs static historical facts.
3. **Inter-Claim Dependency Graph**: Cycle-safe DAG cascading review flags when foundational claims break.
4. **Press-Release & Mirror Independence Deduplication**: Normalized URL + press-wire pattern + 4-gram shingle grouping preventing consensus inflation.
5. **Typed Scope & Value Normalizer**: Checks currency, billing interval (`monthly` vs `annual`), plan tier, version semver, and region before equality comparison.
6. **Automatic Stale-Answer Repair**: 5 configurable modes with grounded replacement substitution and deterministic re-verification.
7. **Predictive Freshness Risk**: Interpretable heuristic risk score (`low`..`critical`) + recommended Watchtower monitoring intervals.
8. **Evidence-Backed Answer Certificates**: Canonical JSON SHA-256 content hashes with optional HMAC-SHA256 signing and offline integrity validation.
9. **Watchtower 2.0 Failure Separation**: Distinguishes `temporary_api_failure` from `actual_factual_change`, preserving prior verdicts during transient outages.
10. **Offline vs Live Evidence Replay 2.0 + Multi-Surface Parity**: 0-network historical reconstruction alongside explicit live re-verification across API, SDK, CLI, Proxy, Plugin Hook, and Dashboard.
