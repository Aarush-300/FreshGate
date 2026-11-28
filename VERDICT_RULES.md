# Deterministic Verdict Settlement Rules (`R0`–`R7`)

In FreshGate 2.0 ([core/verdict_engine.py](core/verdict_engine.py)), LLM outputs propose claim decompositions, candidate stances, effective dates, and extracted values, **never final verdicts**. All final canonical and legacy verdicts are settled strictly by deterministic rule evaluation over admissible, quote-validated, deduplicated evidence.

---

## Rule Hierarchy (`R0` to `R7`)

| Rule ID | Condition | Canonical Verdict | Legacy Verdict Mapping | Reason Code |
| --- | --- | --- | --- | --- |
| **`R0_NOT_APPLICABLE`** | `verifiability_status` or `type` in `{opinion, prediction, hypothetical, creative, subjective, non_verifiable}` | `NOT_APPLICABLE` | `confirmed` | `NON_VERIFIABLE_STATEMENT` |
| **`R1_NO_ADMISSIBLE_EVIDENCE`** | Zero admissible evidence items remain after rejecting fabricated quotes, unvalidated-no-content items, and explicit invalidations | `UNVERIFIABLE` | `unverifiable` | `ALL_EVIDENCE_REJECTED`, `RETRIEVAL_ERROR`, `BUDGET_EXHAUSTED`, or `INSUFFICIENT_EVIDENCE` |
| **`R2_UNRESOLVED_CONFLICT`** | Credible supporting and contradicting items coexist without established material transition (`~material_transition_established`) and neither holds primary authority over a purely low community source (`< 0.50`) | `CONFLICTING` | `partially_supported` | `CONFLICTING_CREDIBLE_EVIDENCE` |
| **`R1B_EXTRACT_GATE`** | Complex contradiction (`require_extracted_for_complex=True`) lacks primary authority and full `/extract` match | `UNVERIFIABLE` | `unverifiable` | `EXTRACT_REQUIRED_FOR_CONTRADICTION` |
| **`R3_STALE_TRANSITION`** | Contradicting/superseding dominance AND `temporal_analysis.material_transition_established == True` AND `original_correctness == "correct"` | `STALE` | `contradicted` | `MATERIAL_FACT_CHANGED` |
| **`R4_INCORRECT_AT_ORIGIN`** | Contradicting dominance AND `temporal_analysis.original_correctness == "incorrect"` (effective change occurred strictly before `answer_generated_at` or closed historical contradiction) | `INCORRECT_AT_ORIGIN` | `contradicted` | `FALSE_AT_GENERATION_TIME` |
| **`R5_CURRENT_CONTRADICTION`** | Contradicting dominance without provable origin truth or pre-origin timestamp | `CONTRADICTED` | `contradicted` | `CONTRADICTED_ORIGIN_UNKNOWN` |
| **`R6A_EXTRACT_GATE`** | Policy `require_quotation_validation` fails full extract check on non-primary support | `UNVERIFIABLE` | `unverifiable` | `EXTRACT_REQUIRED_FOR_SUPPORT` |
| **`R6B_CORROBORATION_GATE`** | Support lacks primary authority (`sup_primary=False`), has `< 2` independent groups (`sup_groups < 2`), and fails single-source threshold (including rejecting multi-copy wire mirrors `grp-wire-*` or low-quality snippets `< 0.45`) | `UNVERIFIABLE` | `unverifiable` | `INSUFFICIENT_CORROBORATION` |
| **`R6_SUPPORTED`** | Sufficient independent or primary quote-validated support | `SUPPORTED` | `confirmed` | `VALIDATED_SUPPORT` |
| **`R7_ABSTAIN`** | Safe fallback when no affirmative or contradicting rule matches | `UNVERIFIABLE` | `unverifiable` | `DEFAULT_ABSTENTION` |

---

## Admissibility & Independence Invariants

- **Policy Cannot Override Truth (`core/policies.py`)**: Policies can raise evidence requirements (minimum independent sources, required authority, score thresholds, required quotation extract validation) to reject/block weak support (`accepted = False`), **never** rewrite `UNVERIFIABLE`, `CONTRADICTED`, `STALE`, or `INCORRECT_AT_ORIGIN` into `SUPPORTED`.
- **Wire Syndication Invariant**: Replicated wire copies (`PR Newswire`, `Business Wire`, `GlobeNewswire`, or 4-gram shingle clusters) share a single `independence_group_id` (`grp-wire-...`), preventing synthetic agreement inflation (`sup_groups == 1`) from qualifying as multi-source corroboration.
- **API Failure Isolation**: Search/extract timeouts or rate limits populate `retrieval_error` and resolve exclusively to `UNVERIFIABLE` (`RETRIEVAL_ERROR`), never flipping previously confirmed Watchtower claims to `STALE` or `contradicted`.
