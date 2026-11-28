# FreshGate 2.0 Repeatable Demo Guide

This guide walks through the **7 deterministic offline scenarios** implemented in [scripts/demo_freshgate2.py](scripts/demo_freshgate2.py) (explicitly marked `mode: "deterministic_offline_fixtures"` so fixture runs are never confused with live API verification).

---

## Run the 7-Scenario Suite

```powershell
cd C:\Users\aryan\FreshGate - Copy\FreshGate
.\.venv\Scripts\python.exe scripts/demo_freshgate2.py
```

### Scenarios Demonstrated & Observed Outputs

1. **Scenario 1 — Genuine Staleness + Auto-Repair + Answer Certificate**
   - Input: `"Product X costs $20 monthly."` (`generated_at: "2026-01-15"`, `mode: "deep"`, `repair_mode: "auto_repair"`)
   - Evidence: Archive (`2026-01-10`, `$20`) + Official pricing changelog (`effective 2026-02-01`, `$30`).
   - Observed: `verdict="STALE"`, `score=11`, `corrected_answer="Product X costs $30 monthly. [Source: https://productx.com/pricing]"`, `effective_date="2026-02-01"`, `certificate_valid=True`.
2. **Scenario 2 — `INCORRECT_AT_ORIGIN` (Publication Date vs Effective Date Trap)**
   - Input: `"WidgetPro launched in 2020 for $99."` (`generated_at: "2026-02-15"`)
   - Evidence: Published `"2026-03-01"` but text states `"launched at $149 effective 2020-05-01"`.
   - Observed: `verdict="INCORRECT_AT_ORIGIN"`, `original_correctness="incorrect"`.
3. **Scenario 3 — Watchtower 2.0 Revision Lineage & Truth Graph Transition**
   - Records two immutable revisions (`$20` -> `$30`) and logs Watchtower check transition.
   - Observed: `transition_kind="actual_factual_change"`, `revision_count=2`.
4. **Scenario 4 — Interceptor / Gateway Auto-Repair with Deterministic Re-Verification**
   - Input: `"Product X costs $20 monthly."` with `repair_mode="auto_repair"`.
   - Observed: `repaired=True`, `repair_reverified=True`.
5. **Scenario 5 — Offline Historical Evidence Replay (Zero Network Calls)**
   - Reconstructs Scenario 1 from persisted SQLite session + immutable `source_revisions` + `decision_traces` + certificate.
   - Observed: `network_calls=0`, `revisions_recovered=2`.
6. **Scenario 6 — Adversarial Defenses (Fabricated Quote Rejection & Syndication Dedup)**
   - Tests fabricated LLM quotation (not present in source body) AND 5 duplicate press-wire mirrors.
   - Observed: `fabricated_quote_rejected_verdict="UNVERIFIABLE"`, `five_wire_mirrors_unique_groups=1`.
7. **Scenario 7 — Explicit Abstention under Insufficient Evidence**
   - Input: `"MysteryCoin reserve audit happened last week."` with zero retrieved sources.
   - Observed: `verdict="UNVERIFIABLE"`, `reason_code="INSUFFICIENT_EVIDENCE"`.

---

## Interactive Dashboard & Live Verification Workflow

1. Start FreshGate: `.\.venv\Scripts\python.exe -m uvicorn server.app:app --host 127.0.0.1 --port 8000`.
2. Sign in or provide API headers, open the **Verify** tab ([App.tsx](dashboard/src/App.tsx)), set `Answer Generated At`, `Verification Mode` (`adaptive` / `deep`), and `Repair Mode` (`auto_repair`).
3. Inspect the **FreshGate 2.0 Intelligence Panel** ([FreshGateV2Panel.tsx](dashboard/src/FreshGateV2Panel.tsx)) for 7-class badges, 5 temporal clock badges, quote validation status, `SearchExecutions`, Dependency DAG cascade indicators, Certificate hash copy/verify controls, and `Replay 2.0` Offline vs Live comparison.
