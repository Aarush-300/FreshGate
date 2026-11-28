# FreshGate 2.0 Temporal Intelligence Engine & Truth Graph

Traditional RAG and fact checkers collapse time into a single metadata date (`published_date`), causing two frequent errors: marking timeless scientific/historical facts stale merely because a reference page is old, or confusing claims that were already wrong at generation time (`INCORRECT_AT_ORIGIN`) with claims invalidated by a later real-world change (`STALE`).

---

## Five-Clock Separation (`core/temporal.py`)

FreshGate 2.0 extracts and stores five distinct temporal clocks per claim and evidence item:

1. **`answer_generated_at`**: When the AI answer or claim was produced (caller-supplied or implicit check baseline).
2. **`effective_at`** + **`TemporalInterval`**: When the underlying real-world fact actually changed or took effect—parsed directly from evidence prose (e.g., `"effective February 1, 2026"`, `"took effect 2026-01-01"`, `"since May 2024"`) rather than assuming page publication equals fact effective date.
3. **`published_at`**: When the publisher posted the webpage or article.
4. **`updated_at`**: Last explicit editorial revision timestamp on the source document.
5. **`retrieved_at`**: Exact UTC timestamp when Tavily retrieved/extracted the document.

---

## Temporal Decision Matrix

```mermaid
flowchart TD
    Q{"Admissible Evidence Stance"}
    Q -- "Supporting only" --> SUP["SUPPORTED (Static old publication dates preserved at full recency)"]
    Q -- "Unresolved Support vs Contradiction" --> CONF["CONFLICTING"]
    Q -- "Contradicting / Superseding" --> T{"Effective Date vs answer_generated_at"}
    T -- "Transition text ('previously X, raised to Y') or effective_at > generated_at" --> STALE["STALE (original_correctness = correct, material_transition = true)"]
    T -- "effective_at < generated_at OR contradicted closed historical event" --> ORIGIN["INCORRECT_AT_ORIGIN (original_correctness = incorrect)"]
    T -- "Missing generated_at & no transition cue" --> CONTR["CONTRADICTED (original_correctness = unknown)"]
```

### Handling Granularity & Ambiguity
- Date comparisons (`compare_dates_granularity_aware`) truncate comparison to the coarser precision (`year`, `month`, or `day`) so a coarse `"YYYY-02"` reference on the same month as `generated_at = "2026-02-15"` returns `0` (`uncertain = True`) instead of guessing ordering!
- Static / closed historical facts (`scientific_facts`, `historical_facts`, physical constants) ignore old `published_at` timestamps when evaluating `temporal_recency` (`1.0`), ensuring valid 2010 academic citations do not lose freshness score (`test_property_five_clocks_and_age_never_falsely_marks_stale`).

---

## Temporal Truth Graph (`core/temporal_graph.py`)

`TemporalTruthGraph` persists structured `(entity, attribute)` assertions (`temporal_states`) and verified state transitions (`temporal_events`) linked directly to immutable `source_revision_id` records:

- **`was_correct_at_origin`**: True/False/None evaluated at `generated_at`.
- **`is_correct_today`**: Whether latest active state still matches `claimed_value`.
- **`when_became_outdated`**: Exact `effective_change_date` and uncertainty interval of the transition event.
- **`replacement_state`**: Authoritative current value from the newest official transition record.
- **`history`**: Chronological revision trail enabling `GET /api/v2/temporal-graph/{entity}` inspection and cascade alerts.
