# Known Limitations, Design Trade-offs & External Host Blockers

This document candidly records observed runtime constraints, architectural trade-offs, and external toolchain blockers encountered on the build environment.

---

## 1. Observed Runtime & Algorithmic Trade-Offs

- **Triage Filtering of Static `"other"` Claims (`LIVE-02` & `LIVE-03`)**:
  Preserving FreshGate's existing `triage_claims()` contract (`tests/test_extractor_triage.py`) skips live web searches when an extracted claim is classified as `"other"` (non-volatile general facts). In our live `--live` check, `"The speed of light..."` (`LIVE-02`) and `"Tavily provides both search and extract REST endpoints..."` (`LIVE-03` categorized as `"other"` by the Groq LLM extractor) passed through with `api_calls = 0` (`status="completed"`). Callers requiring mandatory verification of non-volatile category claims should ensure explicit factual category assignment or configure custom policy categories.
- **Groq Free-Tier Token-Per-Minute (TPM) Budget**:
  During live testing against the `.env`-configured `openai/gpt-oss-20b` endpoint (`8,000 TPM` on-demand quota), multi-pass extracts initially hit request/burst size limits. We dynamically bounded judge prompt evidence length (`~5,200` chars total across up to 10 sources) and recommend `gpt-4o-mini` / higher-TPM endpoints or request spacing (`bench/run_v2_benchmark.py --live`) for continuous concurrent verification.
- **Uncalibrated Heuristic Confidence**:
  `verification_confidence` in `core/scoring_v2.py` is explicitly marked `"uncalibrated_heuristic"` (`verification_confidence_label`) rather than empirically calibrated posterior probabilities; freshness scores should be interpreted as auditable multi-factor summaries rather than calibrated probabilities.
- **Offline Synthetic Fixtures vs Open Web Generalization**:
  Levels 1 & 2 benchmarks (`340` claims) and the 8-arm ablation study validate deterministic rules, Temporal Truth Graph transitions, quotation verification, and pipeline orchestration under reproducible fixtures (`0.9944`–`1.0000`), and should not be misquoted as open-web accuracy benchmarks.
- **MongoDB Live Unit Testing**:
  While `MongoV2Store` ([core/mongo_store_v2.py](core/mongo_store_v2.py)) and index definitions ([core/mongo.py](core/mongo.py)) share query/scoping contracts with `SQLiteV2Store` and import cleanly, runtime automated test assertions execute against SQLite (`SQLiteFeatureStore` + `SQLiteV2Store`) so offline CI never depends on external cloud MongoDB Atlas latency or network availability.

---

## 2. External Toolchain Blockers on Windows Build Host

Direct toolchain verification on the host (`shutil.which`) confirmed:
- **`go` (`False`)**: The Go compiler (`go 1.27.3` + `cgo`) is not installed on this Windows host, blocking recompilation and `go test ./...` execution inside [plugin/](plugin/). The pre-built Linux shared object [plugin/freshgate.so](plugin/freshgate.so) remains untouched and Python Gateway endpoint `POST /api/plugin/verify` tests pass cleanly. Building/running native Bifrost `.so` dynamic plugins requires Linux / WSL2 with Go + CGO.
- **`docker` (`False`)**: Docker Desktop / Docker CLI is not installed on this Windows host, blocking live `docker build` and `docker compose up` runtime checks. [Dockerfile](Dockerfile) (`COPY freshgate/ ./freshgate/` added cleanly alongside existing services) and [docker-compose.yml](docker-compose.yml) remain ready for Linux/Docker environments, and FastAPI startup was verified directly via local Uvicorn (`GET /health` & `/health/ready` 200 OK).

---

## 3. SQLite Windows NTFS Performance Behavior

On Windows NTFS, SQLite `WAL` mode checkpoints and unlinks `-wal`/`-shm` handles when the last per-request connection closes (`~19-25 ms` per commit). FreshGate 2.0 switches SQLite stores on Windows (`os.name == "nt"`) cleanly to ACID `TRUNCATE` rollback journaling alongside an `mtime`-validated read mirror in `SQLiteClaimCache`, optional `foreign_keys=False` on snapshot inserts, direct dictionary certificate generation, and single-transaction batch persistence on shared local SQLite paths, bringing unit warm evaluation latency under the `< 20.0 ms` threshold (`18.35 ms`). Multi-worker deployed instances should use PostgreSQL/MongoDB (`FRESHGATE_STORE=mongo`) + Redis for horizontal concurrency.
