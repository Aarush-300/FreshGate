# API & Backward Compatibility Specification

FreshGate 2.0 expands the platform cleanly across REST endpoints, native plugin contracts, OpenAI proxy routes, CLI flags, and Python SDK without removing or breaking any existing FreshGate 1.0 contract.

---

## Compatibility Guarantees

- **Legacy Field Preservation**: `VerificationResult` retains `claims`, `summary`, `status`, `error`, `provider_health`, and `policy_evaluation`. Every `Claim` keeps `id`, `text`, `type`, `verdict` (`confirmed`, `contradicted`, `partially_supported`, `unverifiable`), `score` (`0`–`100`), `confidence`, `explanation`, `sources`, `correction`, `cached`, `verification_id`, and `claim_fingerprint`.
- **Additive V2 Metadata**: `VerificationResult` adds `answer_generated_at`, `verification_mode`, `repair_mode`, `corrected_answer`, `repair_records`, `dependency_graph`, `temporal_timeline`, `search_executions`, `certificate`, `score_summary`, and `freshness_risk_summary`.
- **Bifrost Go Plugin Contract (`POST /api/plugin/verify`)**: Preserves request `{answer}`, response headers (`X-FreshGate-Plugin`, `X-FreshGate-Status`, `X-FreshGate-Score`, `X-FreshGate-Stale-Count`), and optional `generated_at`/`mode`/`repair_mode` defaults cleanly.
- **OpenAI Proxy & Streaming**: `/v1/chat/completions` and `/proxy/v1/chat/completions` support additive `auto_repair` replacement in `enforce` mode when staleness is detected; streaming responses continue emitting SSE tokens untouched while exposing `X-FreshGate-Stream-Verification: deferred-incomplete-stream` and `/api/stream/verification/{completion_id}` lookup.

---

## Endpoint Matrix

| Endpoint | Method | Purpose | Auth / Isolation |
| --- | --- | --- | --- |
| `/verify`, `/verify/upload` | `POST` | Standard / multipart / JSON document verification with `generated_at`, `mode`, `repair_mode`, `bypass_cache`, `latency_budget_ms` | Session user, API key, or per-request headers |
| `/api/plugin/verify` | `POST` | Native Bifrost plugin synchronous/async hook verification | `FRESHGATE_API_KEY` |
| `/v1/chat/completions`, `/proxy/v1/chat/completions` | `POST` | OpenAI proxy (`shadow`, `warn`, `enforce`, optional `auto_repair`) + SSE stream capture | `FRESHGATE_API_KEY` |
| `/api/v2/intelligence` | `GET` | Recent V2 sessions, summary metrics, recent certificates | User session / Admin (`hmac.compare_digest`), strict `owner_id` scoping |
| `/api/v2/temporal-graph/{entity}` | `GET` | Entity/attribute state history and transitions in Temporal Truth Graph | User session / Admin |
| `/api/v2/certificates/{verification_id}` | `GET` | Retrieve stored certificate JSON | User session (`owner_id` check) / Admin |
| `/api/v2/certificates/verify` | `POST` | Offline cryptographic integrity verification of a certificate & optional `answer_text` | User session / Admin |
| `/api/v2/revisions` | `GET` | Immutable source revision lineage for a `canonical_url` | User session / Admin |
| `/api/v2/dependencies` | `POST` | Analyze multi-claim dependency DAG & review propagation cascade | User session / Admin |
| `/api/v2/replay/{verification_id}/historical` | `GET` | Zero-network offline V2 reconstruction (revisions + trace + certificate) | Strict `owner_id` check |
| `/api/v2/replay/{verification_id}/live` | `POST` | Explicit live re-verification against current web evidence (`bypass_cache=True`) | Strict `owner_id` check + configured credentials |

---

## Python SDK (`freshgate/__init__.py`) & CLI (`cli/`)

- **Python SDK**:
  - `freshgate.verify(answer, *, generated_at=None, mode="standard", repair_mode="suggest_corrections", policy_id=None, bypass_cache=False, latency_budget_ms=None)`
  - `await freshgate.verify_async(...)`
  - `await freshgate.verify_batch(answers, ...)`
  - Returns `FreshGateResponse` exposing unified `verdict`, `canonical_verdicts`, `freshness_score`, `corrected_answer`, `certificate`, `dependency_graph`, and offline `replay_historical(verification_id)`.
- **Developer CLI**:
  - `freshgate verify` accepts `--generated-at`, `--mode`, `--repair-mode`, `--bypass-cache`.
  - New subcommands `freshgate certificate <verification_id>` and `freshgate replay <verification_id> [--live]`.
