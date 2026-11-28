# FreshGate

FreshGate checks whether the time-sensitive claims in an AI answer still hold up. Give it a support reply, release note, or other generated text. It identifies individual claims, retrieves evidence with Tavily, and returns a verdict, a freshness score, and the passages behind the decision.

For example, “Python 2.7 is currently supported” makes a claim about a particular point in time. A vendor’s end-of-support notice can establish when support ended. If you also supply the date the answer was written, FreshGate can distinguish an answer that went stale from one that was already wrong.

## Run locally

Start in the project directory containing `run.ps1`, `requirements.txt`, and `dashboard/`. Use Python 3.11+ and Node.js 22.12+ with npm. The local configuration uses SQLite. Live dashboard checks need a Tavily key and a configured AI provider.

### Windows

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
.\run.ps1
```

The launcher prepares the virtual environment, installs missing dependencies, builds the dashboard when needed, and prints the address to open. It starts at **http://127.0.0.1:8127** and tries the next free port if the default is busy. Set `$env:FRESHGATE_PORT` before launching to choose a specific port.

### macOS or Linux

```bash
test -f .env || cp .env.example .env
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/install_evidence_model.py
npm ci --prefix dashboard
npm run build --prefix dashboard
python -m uvicorn server.app:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000** for this manual launch. Both launch methods serve the dashboard at `/` and the interactive API documentation at `/docs`.

## Verify your first answer

1. Create a local account or sign in. In **Profile**, select your AI provider and model, enter its API key if required, and save your Tavily key. Dashboard checks use the signed-in user’s credentials. The server-level keys in `.env` serve the gateway and plugin.
2. Open **Verify**. Paste `Python 2.7 is currently supported.` or upload a document. Run verification and select a claim in the results.
3. Read the verdict and explanation, then open a citation to check its wording, date, and scope. The topic brief draws up to six distinct lines from the returned excerpts. The news section highlights the newest dated excerpt available for that claim. Thin or undated evidence can produce a shorter brief or no dated update.
4. Choose **Monitor claim** to schedule future checks in **Watchtower**. Use **Replay** to compare saved observations when the evidence or verdict changes.

**Policy Studio** configures evidence requirements, **Audit log** records verification runs, and **System** shows service and provider health.

## Read a verification result

| Canonical verdict | What the evidence establishes |
| --- | --- |
| `SUPPORTED` | Admissible sources support the claim. |
| `STALE` | The claim held when the answer was generated and a later change made it outdated. |
| `INCORRECT_AT_ORIGIN` | The available dates place the contradiction at or before generation. |
| `CONTRADICTED` | Current evidence contradicts the claim. Its status at generation may be unknown. |
| `CONFLICTING` | Credible sources disagree and their timing does not resolve the disagreement. |
| `UNVERIFIABLE` | The check lacks enough admissible evidence to settle the claim. |
| `NOT_APPLICABLE` | The statement falls outside factual verification, such as an opinion. |

The API can return both a canonical verdict and a simpler dashboard label such as `confirmed` or `contradicted`. The **freshness score** is a 0–100 rating calculated after the verdict, using evidence properties such as recency, authority, and agreement. A score of 52 on an unresolved claim expresses the scorer’s rating for that evidence. FreshGate does not assign a probability of truth. **Mean score** averages the claims that received a score. A factual sentence can also be skipped during volatility triage and receive no score.

## How verification works

1. **Extract and triage.** The pipeline separates factual assertions, identifies facts likely to change, and checks for a reusable result under the active policy.
2. **Search and extract.** Tavily searches can target official sources, historical evidence, recent leadership news, or evidence that would overturn the claim. Standard and deep checks can extract selected pages for more context. Routing depends on the claim, mode, and remaining budget.
3. **Validate the evidence.** FreshGate checks proposed quotations against retrieved text, groups syndicated copies, and compares scope such as product tier, currency, or billing period. A page’s publication date and a change’s effective date are tracked separately.
4. **Settle and record.** Rules combine admissible evidence, dates, and source independence. If the remote judge cannot attribute its decision to sources, a local English-language inference model compares retrieved passages with the claim and classifies support, contradiction, or neutral context. Directional assessments still undergo quote validation and source checks. The Windows launcher installs the pinned tokenizer and quantized model (about 96 MB) on first use. See the [model card](https://huggingface.co/Xenova/nli-deberta-v3-xsmall).

Document uploads process extracted text in batches. Factual claims, including historical statements, are eligible for verification under the selected policy. Word paragraphs and tables and PDF text are supported. Image-only PDF pages require Tesseract OCR or a searchable copy. Each upload accepts up to 50,000 extracted characters.

For the implementation details, see [Tavily integration](TAVILY_INTEGRATION.md), [temporal reasoning](TEMPORAL_ENGINE.md), and [verdict rules](VERDICT_RULES.md).

## Use the API or CLI

`POST /verify` accepts an `answer` and optional fields including `generated_at`, `mode`, and `policy_id`. Supplying a generation date is especially useful for historical checks. This example uses the default OpenAI provider and the manual server address. Set the two key variables in your shell and substitute the address printed by your launcher.

```bash
curl http://127.0.0.1:8000/verify \
  -H "Content-Type: application/json" \
  -H "X-LLM-API-Key: $OPENAI_API_KEY" \
  -H "X-Tavily-API-Key: $TAVILY_API_KEY" \
  -d '{"answer":"Python 2.7 is currently supported.","generated_at":"2026-01-01","mode":"standard"}'
```

The response includes a run-level `summary` and a `claims` array. For each checked claim, inspect `verdict`, `explanation`, `score`, and `sources`; the detailed engine also supplies `canonical_verdict` and `reason_code`.

From the project root with the virtual environment active, the CLI can run the same check. For the Windows launcher's default address:

```shell
python -m cli status --url http://127.0.0.1:8127
python -m cli verify --url http://127.0.0.1:8127 --text "Python 2.7 is currently supported." --generated-at 2026-01-01 --format json
```

CLI verification reads `OPENAI_API_KEY` and `TAVILY_API_KEY` from the shell environment. Gateway integrations include an OpenAI-compatible chat proxy and a native Bifrost hook. See the [CLI guide](docs/developer-cli.md), [plugin setup](plugin/README.md), and [environment template](.env.example) for integration and storage settings.

## Tests, demo, and evaluation

With the virtual environment active, install the development dependencies and run the offline checks:

```shell
python -m pip install -r requirements-dev.txt
python -m pytest -m "not live" -q
python scripts/demo_freshgate2.py
python bench/run_v2_benchmark.py
```

The demo uses recorded or synthetic fixtures and runs without live provider keys. The recorded pipeline benchmark matched **179 of 180** expected development verdicts and **160 of 160** held-out fixture verdicts. Open-web coverage is a separate question. In the four-case live evaluation, two factual statements were skipped during volatility triage. The Python 2.7 case reached a verdict in **7.05 seconds**, using **5 API calls and 6 credits**. See the [benchmark report](BENCHMARK_RESULTS.md) and [known limitations](KNOWN_LIMITATIONS.md) for the datasets, conditions, and individual outcomes.

## Repository guide

| Path | Contents |
| --- | --- |
| [core/](core/) | Extraction, Tavily retrieval, evidence validation, verdicts, scoring, and persistence |
| [server/](server/) | FastAPI application, authentication, proxy, and feature routes |
| [dashboard/](dashboard/) | React and TypeScript dashboard |
| [cli/](cli/) and [freshgate/](freshgate/) | Command-line client and Python SDK |
| [plugin/](plugin/) | Native Bifrost gateway integration |
| [tests/](tests/) and [bench/](bench/) | Regression tests, fixtures, and benchmark runners |
| [docs/](docs/) | Feature guides and operations documentation |

FreshGate is distributed under the [MIT License](LICENSE).
