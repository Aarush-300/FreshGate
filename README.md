# FreshGate 2.0

FreshGate 2.0 is a **temporally grounded, evidence-validated AI claim verification and stale-answer prevention gateway**. Built around the **Tavily Search (`/search`)** and **Tavily Extract (`/extract`)** REST APIs, FreshGate 2.0 separates what an answer claimed at generation time from what authoritative web sources establish today—distinguishing claims that became outdated (`STALE`) from claims that were already false when generated (`INCORRECT_AT_ORIGIN`), currently contradicted claims with unknown provenance (`CONTRADICTED`), genuinely disputed facts (`CONFLICTING`), unsupported claims (`UNVERIFIABLE`), and subjective or non-factual statements (`NOT_APPLICABLE`).

FreshGate 2.0 preserves 100% compatibility with existing FreshGate APIs, the native Bifrost Go gateway hook (`POST /api/plugin/verify`), the OpenAI-compatible HTTP proxy (`/v1/chat/completions`, `/proxy/v1/chat/completions`), streaming background verification, Policy Studio, Watchtower monitoring, Evidence Replay, CLI, and React dashboard while adding immutable source revisions, quote-substring verification, 5-clock temporal reasoning, deterministic verdict rules (`R0`–`R7`), a **Temporal Truth Graph**, a **Claim Dependency Graph**, **Predictive Freshness Risk**, **Automatic Stale-Answer Repair**, and **Evidence-Backed Answer Certificates**.

---

## Core Architecture Overview

```mermaid
flowchart LR
    U["AI Answer / LLM Completion / Gateway Traffic"] --> EX["Atomic Claim Extractor & Volatility Classifier"]
    EX --> R0{"Verifiability & R0 Gate"}
    R0 -- "Opinion / Prediction / Hypothetical" --> NA["NOT_APPLICABLE (0 Tavily calls)"]
    R0 -- "Factual Claim" --> DG["Claim Dependency Graph (DAG)"]
    DG --> CH{"Volatility-Aware Cache"}
    CH -- "Hit (unless bypass_cache)" --> SC["Multi-Dimensional Scorer & Risk"]
    CH -- "Miss" --> TV["6-Pass Adaptive Tavily /search + /extract"]
    TV --> SR["Immutable Source Revisions (SHA-256)"]
    SR --> QV["Strict Quotation Validation & Sanitizer"]
    QV --> SA["Entity-Aware Authority & Syndication Dedup"]
    SA --> TC["5-Clock Temporal Analyzer & Truth Graph"]
    TC --> VR["Deterministic Settlement Engine (R0-R7)"]
    VR --> RP["Automatic Repair Engine (5 Modes)"]
    RP --> SC
    SC --> CERT["SHA-256 / HMAC Answer Certificate + Relational Audit"]
```

---

## Key Capabilities & Differentiators

| Capability | FreshGate 1.0 | FreshGate 2.0 | Implementation |
| --- | --- | --- | --- |
| Claim verdicts | 4 legacy (`confirmed`, `contradicted`, `partially_supported`, `unverifiable`) | **7 canonical** (`SUPPORTED`, `STALE`, `INCORRECT_AT_ORIGIN`, `CONTRADICTED`, `CONFLICTING`, `UNVERIFIABLE`, `NOT_APPLICABLE`) + additive legacy mapping | [schemas_v2.py](core/schemas_v2.py), [verdict_engine.py](core/verdict_engine.py) |
| Web retrieval | Single Tavily search snippet pass | **6-pass adaptive Tavily `/search` + `/extract`** (`fast`, `standard`, `deep`, `adaptive`) with retry, coalescing, SSRF protection, and credit telemetry | [tavily_engine.py](core/tavily_engine.py) |
| Quotation grounding | Unchecked LLM quotes against snippets | **NFKC / markdown-folded substring & offset validation** rejecting fabricated and citation-only fragments | [evidence.py](core/evidence.py) |
| Source independence | Counted raw search rows | **Press-wire pattern & 4-gram shingle clustering** deduplicating syndicated mirrors | [source_authority.py](core/source_authority.py) |
| Temporal intelligence | Single `published_date` recency weight | **5-clock separation** (`answer_generated_at`, `published_at`, `updated_at`, `retrieved_at`, `effective_at`) + **Temporal Truth Graph** | [temporal.py](core/temporal.py), [temporal_graph.py](core/temporal_graph.py) |
| Value & scope matching | String/LLM comparison | **Typed value parser** catching currency, billing period (`monthly` vs `annual`), tier, version, and unit mismatches | [value_normalizer.py](core/value_normalizer.py) |
| Multi-claim cascades | Independent claim checks | **Claim Dependency Graph (DAG)** propagating `requires_review` when prerequisite facts change | [dependency_graph.py](core/dependency_graph.py) |
| Stale-answer repair | Advisory text suggestions only | **5 configurable repair modes** (`detection_only`, `suggest_corrections`, `auto_repair`, `block_unsupported`, `human_review`) with deterministic re-verification | [repair.py](core/repair.py) |
| Integrity receipts | Append-only snapshots | **SHA-256 / optional HMAC Answer Certificates** & offline historical vs live Evidence Replay 2.0 | [certificates.py](core/certificates.py), [replay.py](core/replay.py) |
| Interfaces | HTTP API, Bifrost Go hook, Proxy, CLI, React UI | Same + **`freshgate` Python SDK**, **V2 Intelligence API (`/api/v2/*`)**, **V2 Dashboard Panel**, updated CLI | [freshgate/](freshgate/__init__.py), [v2_intelligence.py](server/routes/v2_intelligence.py) |

---

## Installation & Configuration

### Prerequisites
- **Python 3.11+** (tested locally on Python `3.14.10` in `.venv`)
- **Node.js 22+ & npm** (tested locally building `dashboard/` with Vite 7)
- Optional for production container/native plugin: **Docker** and **Go 1.27.3 + CGO** on Linux/WSL2

### Local Environment Setup

Copy the environment template if you do not already have a `.env` file (never overwrite an existing `.env` with live credentials):

```powershell
# Windows PowerShell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci --prefix dashboard
npm run build --prefix dashboard
```

```bash
# Linux / macOS
test -f .env || cp .env.example .env
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --prefix dashboard
npm run build --prefix dashboard
```

### Important Environment Variables

| Variable | Purpose | Default / Notes |
| --- | --- | --- |
| `TAVILY_API_KEY` | Official Tavily `/search` and `/extract` REST credential | Required for live web retrieval |
| `OPENAI_API_KEY` | LLM provider key for extraction and structured judging | Works with OpenAI, Groq (`OPENAI_BASE_URL`), etc. |
| `OPENAI_BASE_URL` | Custom OpenAI-compatible base URL | e.g. Groq or local vLLM/Ollama |
| `LLM_MODEL` | Model identifier for claim extraction and evidence interpretation | Loaded from `.env` |
| `FRESHGATE_STORE` | Persistence backend: `sqlite` or `mongo` | `sqlite` for local single-user dev |
| `MONGODB_URI` | MongoDB connection string when `FRESHGATE_STORE=mongo` | Used for shared multi-user production |
| `FRESHGATE_SESSION_SECRET` | Signs HTTP sessions and encrypts stored provider credentials | Auto-generated ephemeral secret if unset locally |
| `FRESHGATE_API_KEY` | Shared secret for plugin/proxy/CLI gateway auth | Optional in local dev |
| `FRESHGATE_ADMIN_KEY` | Operator credential for admin audit logs & system views | Required for admin-only inspection |
| `FRESHGATE_CERTIFICATE_SIGNING_KEY` | Optional HMAC-SHA256 key for cryptographic certificate signing | SHA-256 content hash still enforced when unset |
| `FRESHGATE_CACHE_TTL` | Default fallback TTL override for legacy caches | Volatility-aware TTL profiles apply automatically |

---

## Running FreshGate 2.0

### Start Backend Server & Dashboard
```powershell
.\.venv\Scripts\python.exe -m uvicorn server.app:app --host 127.0.0.1 --port 8000
```
Open `http://127.0.0.1:8000` for the built React dashboard (`dashboard/dist/`) and `http://127.0.0.1:8000/docs` for OpenAPI interactive documentation.

### Run the Python SDK
```python
import freshgate

res = freshgate.verify(
    "Product X costs $20 monthly.",
    generated_at="2026-01-15",
    mode="standard",
    repair_mode="auto_repair",
)
print(res.verdict, res.freshness_score, res.corrected_answer)
print(res.certificate["certificate_content_hash"])
```

### Run the Developer CLI
```bash
freshgate verify --answer "Python 2.7 is the currently supported stable Python release." --generated-at 2026-01-15 --mode standard --repair-mode suggest_corrections
freshgate certificate ver-1234567890abcdef
freshgate replay ver-1234567890abcdef --live
```

### Run Tests, Benchmarks, Ablation & Demo
```powershell
# Full offline unit + integration + adversarial pytest suite (249 tests)
.\.venv\Scripts\python.exe -m pytest -m "not live" --basetemp=".pytest_tmp" -q

# 7-scenario repeatable offline demonstration
.\.venv\Scripts\python.exe scripts/demo_freshgate2.py

# 3-level V2 benchmark (add --live to also exercise live Tavily + configured LLM)
.\.venv\Scripts\python.exe bench/run_v2_benchmark.py

# 8-arm progressive ablation study (160 held-out claims)
.\.venv\Scripts\python.exe bench/run_v2_ablation.py
```

---

## Project Layout & Documentation Map

- Core engine: [core/](core/) (`pipeline.py`, `verifier_orchestrator.py`, `tavily_engine.py`, `evidence.py`, `temporal.py`, `temporal_graph.py`, `verdict_engine.py`, `dependency_graph.py`, `repair.py`, `certificates.py`, `persistence_v2.py`, `mongo_store_v2.py`)
- Server & V2 API: [server/](server/) (`app.py`, `routes/v2_intelligence.py`, `routes/policies.py`, `routes/watchtower.py`, `routes/replay.py`)
- Native Bifrost plugin: [plugin/](plugin/) (`freshgate_plugin.go`, `freshgate.so`)
- Python SDK & CLI: [freshgate/](freshgate/__init__.py), [cli/](cli/)
- Frontend Dashboard: [dashboard/src/](dashboard/src/) (`App.tsx`, `FreshGateV2Panel.tsx`)
- V2 Documentation Suite:
  - [ARCHITECTURE.md](ARCHITECTURE.md) | [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | [MIGRATION_REPORT.md](MIGRATION_REPORT.md)
  - [TEMPORAL_ENGINE.md](TEMPORAL_ENGINE.md) | [TAVILY_INTEGRATION.md](TAVILY_INTEGRATION.md) | [VERDICT_RULES.md](VERDICT_RULES.md)
  - [API_COMPATIBILITY.md](API_COMPATIBILITY.md) | [SECURITY.md](SECURITY.md) | [REGRESSION_REPORT.md](REGRESSION_REPORT.md)
  - [BENCHMARK_RESULTS.md](BENCHMARK_RESULTS.md) | [ABLATION_STUDY.md](ABLATION_STUDY.md) | [DEMO_GUIDE.md](DEMO_GUIDE.md)
  - [JUDGING_RUBRIC.md](JUDGING_RUBRIC.md) | [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md)
  - Existing FreshGate guides preserved in [docs/](docs/).

Released under the [MIT License](LICENSE).
