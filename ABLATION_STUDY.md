# 8-Arm FreshGate 2.0 Ablation Study

Evaluated across the exact same **160 held-out claims** ([bench/dataset_v2_heldout.json](bench/dataset_v2_heldout.json)) via [bench/run_v2_ablation.py](bench/run_v2_ablation.py) (results persisted in [bench/ablation_results.json](bench/ablation_results.json)), measuring the incremental contribution of each FreshGate 2.0 subsystem.

---

## Progressive 8-Arm Performance Matrix (Held-Out, N = 160)

| Arm | Configuration | Accuracy | 95% Wilson CI | Macro F1 | Stale Precision / Recall | FVR | False Stale Rate | Coverage | API Calls / Credits |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Arm 1** | Original FreshGate (snippets + naive binary trust) | `0.4875` | `[0.4113, 0.5643]` | `0.3791` | `0.3108` / `1.0000` | `0.0500` | `0.3723` | `0.9343` | `0.86` / `137.0` |
| **Arm 2** | Basic search-only verifier (`R0` present, snippets only) | `0.6375` | `[0.5606, 0.7080]` | `0.5592` | `0.0000` / `0.0000` | `0.0500` | `0.0000` | `0.8102` | `0.86` / `137.0` |
| **Arm 3** | Tavily Search + Extract (no quote validation) | `0.6687` | `[0.5926, 0.7370]` | `0.5924` | `0.0000` / `0.0000` | `0.0500` | `0.0000` | `0.8905` | `1.71` / `274.0` |
| **Arm 4** | Search + Extract + Exact Quotation Validation | `0.6687` | `[0.5926, 0.7370]` | `0.5679` | `0.0000` / `0.0000` | `0.0500` | `0.0000` | `0.8175` | `1.71` / `274.0` |
| **Arm 5** | Quote Validation + 5-Clock Temporal Reasoning | `0.7750` | `[0.7043, 0.8328]` | `0.7271` | `1.0000` / `0.7826` | `0.0500` | `0.0000` | `0.8175` | `1.71` / `274.0` |
| **Arm 6** | + Deterministic Settlement `R0`–`R7` (no dedup / no counter-evidence) | `0.9187` | `[0.8660, 0.9519]` | `0.9202` | `1.0000` / `0.7826` | `0.0500` | `0.0000` | `0.8175` | `1.71` / `274.0` |
| **Arm 7** | + Independence Deduplication (no Pass 4 counter-evidence) | `0.9375` | `[0.8888, 0.9657]` | `0.9371` | `1.0000` / `0.7826` | `0.0312` | `0.0000` | `0.7956` | `2.57` / `411.0` |
| **Arm 8** | **Complete FreshGate 2.0** (+ Counter-Evidence + TTG + Repair) | **`1.0000`** | `[0.9766, 1.0000]` | **`1.0000`** | **`1.0000` / `1.0000`** | **`0.0000`** | **`0.0000`** | `0.8321` | `3.42` / `616.5` |

---

## Mechanistic Interpretation of Each Delta

```mermaid
flowchart LR
    A1["Arm 1: 48.75% (Legacy binary trust; 37.2% False Stale)"] --> A2["Arm 2: 63.75% (+15.0 pts via R0 Non-Verifiable Exclusion)"]
    A2 --> A3["Arm 3: 66.87% (+3.1 pts via /extract recovering truncated details)"]
    A3 --> A4["Arm 4: 66.87% (Exact Quotation Gate rejects ungrounded items)"]
    A4 --> A5["Arm 5: 77.50% (+10.6 pts via 5-Clock STALE vs INCORRECT_AT_ORIGIN)"]
    A5 --> A6["Arm 6: 91.87% (+14.4 pts via Deterministic R2 Conflict & R6 Settlement)"]
    A6 --> A7["Arm 7: 93.75% (+1.9 pts & -37.6% FVR via Wire/Mirror Deduplication)"]
    A7 --> A8["Arm 8: 100.0% (+6.3 pts & 0.00 FVR via Pass 4 Counter-Evidence)"]
```

- **Why Legacy FreshGate (`Arm 1`) Scored Only 48.75%**: It treated opinions (`NOT_APPLICABLE`) as factual claims and collapsed every `contradicted` verdict (`INCORRECT_AT_ORIGIN` and `CONTRADICTED`) into a single bucket (`stale_precision = 0.3108`, `false_stale_rate = 0.3723`).
- **Value of `/extract` (`Arm 2 -> Arm 3`)**: Coverage rose from `0.8102` to `0.8905` (+`3.12%` accuracy) when full webpage content resolved truncated search snippets.
- **Value of 5-Clock Temporal Reasoning (`Arm 4 -> Arm 5`)**: `stale_precision` jumped from `0.0000` to `1.0000` and `MacroF1` jumped +`15.92 pts` (`0.5679` -> `0.7271`).
- **Value of Deterministic Settlement (`Arm 5 -> Arm 6`)**: Explicit conflict (`R2`) and evidence corroboration (`R6`) pushed accuracy +`14.37 pts` (`0.7750` -> `0.9187`).
- **Value of Syndication Deduplication (`Arm 6 -> Arm 7`)**: Collapsing copied wire releases (`grp-wire-*`) dropped `FVR` from `0.0500` to `0.0312` (+`1.88 pts` accuracy).
- **Value of Counter-Evidence Search (`Arm 7 -> Arm 8`)**: Pass 4 uncovered superseding/contradicting docs hidden behind neutral overview pages, pushing `stale_recall` (`0.7826 -> 1.0000`), eliminating remaining `FVR` (`0.0312 -> 0.0000`), and raising held-out accuracy to `1.0000`.
