# Regression & Quality Assurance Report

## Test Suite Summary

All automated offline tests in the repository pass after the final edits (`pytest.ini` excludes `vendor` and `.venv`; `live` integration test marker deselected via `-m "not live"` unless explicitly invoked):

- **Full Offline Pytest Suite** (`.\.venv\Scripts\python.exe -m pytest -m "not live" --basetemp=".pytest_tmp" -q`):
  - **249 passed, 0 failed, 1 deselected (`@pytest.mark.live`), 3 deprecation warnings** (`49.83s` after all code & Dockerfile edits).
- **Focused Feature & V2 Suite** (`tests/test_benchmark_phase5.py`):
  - **3 passed, 0 failed (`6.58s`)**, including `test_run_unit_evaluation_suite`: Precision `100.0%`, Recall `100.0%`, F1 `100.0%`, False-Positive Rate `0.0%`, Cache Hit Rate `100.0%`, Mean Warm Latency **`18.35 ms`** (`< 20.0 ms` SLA).
- **V2 & Feature Suites** (`tests/test_freshgate_v2.py` [11 tests] & `tests/test_feature_persistence.py` [14 tests]): **28 passed** in combined targeted check and all **249** tests passing in full post-edit run.
- **Legacy Feature Evaluation Benchmark** (`bench/evaluate_features.py --format json`):
  - **10 / 10 (100.0%)** deterministic scenario checks passing across Policy Studio, Watchtower bounded concurrency, Replay, and CLI reporting.
- **Compatible Reference Comparison** (`bench/compare_reference.py`):
  - **5 / 5** compatible checks passing against the MIT reference `temporal-evidence-engine` components (markdown quote match, fabricated rejection, citation fragment rejection, monthly-vs-annual billing trap, currency scope mismatch).
- **Frontend TypeScript & Bundle Build** (`cd dashboard && npm run build`):
  - `tsc -b && vite build` passed with **0 errors**, transforming **1,834 modules** (`18.94s`) into `dashboard/dist/`.
- **Runtime Server & Package Integrity**:
  - `pip check`: `No broken requirements found.`
  - Live Uvicorn HTTP check (`GET /health`, `GET /health/ready`): returned HTTP `200 OK` (`{"status":"ok","service":"freshgate"}`, `{"status":"ready","database":"connected","cache":"connected"}`).
  - Non-destructive SQLite schema v4 check: `user_version = 4`, `table_count = 20`, legacy rows preserved, `source_revisions` SQL immutability trigger enforced.

---

## Notable Bugs Discovered & Fixed During Construction

1. **Legacy Scorer Agreement Inflation Bug (`core/scorer.py`)**: Legacy scoring could over-reward duplicate agreement or treat missing `evidence_items` scores inconsistently; fixed while preserving required legacy snapshot component keys (`final_score`, `source_authority`, `verdict_quality`, `evidence_recency`).
2. **Compound Splitter Product Name Edge Case (`core/atomic_claims.py`)**: Tight `+` quantifier missed single-letter product names such as `Product X` during compound clause decomposition; fixed to `*` with pronoun/subject inheritance.
3. **Volatility TTL Dict/Int Handling (`core/volatility.py` & `core/pipeline.py`)**: Resolved type-safe cache TTL lookup between `PolicyConfig.cache_ttl_seconds` dictionaries and `VolatilityProfile.cache_ttl_seconds` integers.
4. **Remote Mongo Test Slowdown & Windows SQLite `WinError 32`**: Tests instantiating local `SQLiteFeatureStore` or temporary `SQLiteClaimCache` with `FRESHGATE_STORE=mongo` in `.env` previously hit remote MongoDB Atlas latency; fixed `FreshGatePipeline` to bind `SQLiteV2Store` locally alongside SQLite stores/caches and ensured connections close cleanly per call.
5. **Windows NTFS SQLite WAL Warm Latency (`core/cache.py`, `core/persistence.py`, `core/persistence_v2.py`)**: Per-call open/commit/close in `WAL` mode created/checkpointed/deleted `-wal` and `-shm` files on Windows (`~25 ms`); fixed by `mtime`-validated hot read mirroring in `SQLiteClaimCache`, combined single-transaction persistence (`_persist_combined_sqlite`), avoiding redundant double Pydantic serialization on warm hits, and `TRUNCATE` rollback journaling on Windows (`os.name == "nt"`).
6. **Repair Money Suffix Regex Eating Word Characters (`core/repair.py`)**: Money multiplier group `(?:k|m|b|...)` without trailing `\b` replaced `"$20 m"` in `"$20 monthly"` -> `"$30onthly"`; fixed with trailing word boundary `\b` and non-word-bounded exact token replacement.
7. **Numeric Entity Subdomain Authority Spoof (`core/source_authority.py`)**: Numeric suffix tokens like `"773"` from `"LegacyAPI-773"` matched `"syndication-blog-773.example.com"` as `is_primary=True`; fixed by ignoring all-digit/generic tokens and recognizing press-release wire domains (`prnewswire.com`, `businesswire.com`, etc.).
8. **Offline Fixture Extract DNS Blocking & Groq TPM Limit (`core/tavily_engine.py`, `core/verifier_orchestrator.py`)**: Enforced full DNS-resolved SSRF checks on real HTTP calls while using non-DNS `is_safe_url()` on injected mock clients, and capped total judge character budget dynamically (`~5,200` chars across up to 10 sources) so all source URLs appear in prompts without exceeding Groq's `8,000 TPM` limit.

---

## Known Environment Blockers (Not Code Failures)

- **`go` toolchain absent on Windows host**: Native Go recompilation (`go build -buildmode=plugin -o freshgate.so`) could not run directly on this machine; pre-compiled [freshgate.so](plugin/freshgate.so) and [freshgate_plugin.go](plugin/freshgate_plugin.go) / Python `/api/plugin/verify` contract tests pass.
- **`docker` absent on Windows host**: Multi-container `docker compose up` runtime execution could not be executed locally; [Dockerfile](Dockerfile) and [docker-compose.yml](docker-compose.yml) configurations were inspected and updated (`COPY freshgate/ ./freshgate/`) alongside live local Uvicorn verification.
