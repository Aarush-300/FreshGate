# Tavily Integration Architecture (`/search` & `/extract`)

FreshGate 2.0 integrates directly with the official **Tavily Search** (`https://api.tavily.com/search`) and **Tavily Extract** (`https://api.tavily.com/extract`) REST APIs over `httpx.AsyncClient` (`core/tavily_engine.py` and `core/verifier.py`), rather than guessing unverified wrapper abstractions.

---

## REST Parameter & Telemetry Mapping

### `/search` Endpoint
- **Payload Fields**: `api_key`, `query`, `search_depth` (`basic`, `advanced`, `fast`, `ultra-fast`), `topic` (`general`, `news`, `finance`), `max_results`, `include_domains`, `exclude_domains`, `start_date`, `end_date`, `time_range`, `include_raw_content`, `chunks_per_source` (capped `1`–`3` when `search_depth="advanced"`), `include_usage: true`.
- **Auth**: `Authorization: Bearer <TAVILY_API_KEY>` + JSON `api_key` compatibility.
- **Credit Telemetry**: Uses returned `usage.credits` as `measured_credits` when present, alongside explicit fallback `estimated_credits` (`1.0` basic, `2.0` advanced).

### `/extract` Endpoint
- **Payload Fields**: `urls` (capped at max 20 per call per Tavily REST spec), `extract_depth` (`basic`, `advanced`), `format` (`markdown`, `text`), `query`, `chunks_per_source`, `include_published_date: true`, `include_usage: true`.
- **Failure Recording**: Explicitly captures both `results` and `failed_results` into `SearchExecutionRecord` (`result_count`, `failed_count`), persisting full extracted bodies as immutable `source_revisions`.

---

## Adaptive Cost-Aware Routing (`select_routing_profile`)

| Requested Mode | Trigger / Volatility | `search_depth` | Max Queries | `/extract` Enabled | Historical Pass | Counter-Evidence Pass |
| --- | --- | --- | --- | --- | --- | --- |
| `fast` | Fast explicit or low-latency budget (`<= 2000ms`) | `basic` | `min(2, budget_cap)` | `False` | `False` | High-volatility only |
| `standard` | Default general / API checks | Profile-driven | `max(3, min(5, budget_cap + 1))` | `True` (`<= 2` URLs) | If volatile & `generated_at` set | Non-static claims |
| `deep` | Deep audit or `highly_volatile` / `real_time` under `adaptive` | `advanced` | `max(3, min(6, budget_cap + 1))` | `True` (`<= 4` URLs, `advanced`) | `True` | `True` |

---

## 6-Pass Retrieval Strategy

```mermaid
flowchart TD
    P1["Pass 1: Category-Aware Discovery Query"] --> P1B{"Leadership Claim?"}
    P1B -- "Yes" --> NEWS["Pass 1b: News / Month Recency Pass"]
    P1B -- "No" --> P2
    NEWS --> P2["Pass 2: Official Domain Documentation Pass"]
    P2 --> P3{"generated_at Present & Volatile?"}
    P3 -- "Yes" --> HIST["Pass 3: Historical Time Window around generated_at"]
    P3 -- "No" --> P4
    HIST --> P4{"Counter-Evidence Enabled?"}
    P4 -- "Yes" --> CNT["Pass 4: Opposite / Supersession / EOL Query"]
    P4 -- "No" --> P5
    CNT --> P5{"Extract Enabled & Missing raw_content?"}
    P5 -- "Yes" --> EXT["Pass 5: Tavily /extract (with failed_results & SSRF check)"]
    P5 -- "No" --> P6
    EXT --> P6{"Sufficiency Check Incomplete & Budget > 0?"}
    P6 -- "Yes" --> FOL["Pass 6: Exact-Entity Follow-Up Query"]
    P6 -- "No" --> END["Normalized Evidence & Execution Telemetry"]
```

---

## Resilience, Caching & Coalescing

- **Single-Flight Coalescing (`_inflight`)**: Concurrent identical normalized queries share one in-flight async coroutine rather than multiplying Tavily spend.
- **Bounded Semaphore & Jittered Backoff**: Respects HTTP `429 Retry-After` and `5xx` transient retries with exponential backoff + jitter.
- **Strict Cache Bypass**: Setting `bypass_cache=True` bypasses both `SQLiteClaimCache` / Redis AND `TavilyResearchEngine._search_cache` / `_extract_cache`.
- **Test Mock Compatibility**: Supports injected test mocks including `unittest.mock.patch.object(TavilySearchClient, "search")` while passing `pass_name`, `include_domains`, and `recent_news` cleanly when accepted by the mock signature.
