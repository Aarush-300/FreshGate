"""Automatic Stale-Answer Repair engine for FreshGate 2.0.

Generates strictly evidence-backed corrections, supports 5 configurable modes
(detection_only, suggest_corrections, auto_repair, block_unsupported, human_review),
preserves supported claims and formatting, flags unresolved claims explicitly,
and re-verifies every repaired claim against the validated evidence.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from core.schemas_v2 import RepairMode, RepairRecord
from core.value_normalizer import parse_typed_value


def _substitute_claimed_value(original: str, old_val: Optional[str], new_val: Optional[str]) -> Optional[str]:
    if not original or not new_val:
        return None
    new_s = str(new_val).strip()
    if old_val and str(old_val).strip():
        old_s = str(old_val).strip()
        replaced_exact, count_exact = re.subn(rf"(?<!\w){re.escape(old_s)}(?!\w)", new_s, original, count=1)
        if count_exact > 0:
            return replaced_exact
    # Try matching typed number/price/version inside original sentence
    parsed_new = parse_typed_value(new_s)
    if parsed_new.kind == "money":
        replaced, count = re.subn(
            r"(?:US\$|A\$|C\$|S\$|\$|€|£|₹)\s*[\d,]+(?:\.\d+)?(?:\s*(?:k|m|b|million|billion)\b)?",
            new_s,
            original,
            count=1,
            flags=re.IGNORECASE,
        )
        if count > 0:
            return replaced
    elif parsed_new.kind == "version":
        replaced, count = re.subn(r"\bv?\d+\.\d+(?:\.\d+)?(?:-(?:alpha|beta|rc\d*|lts))?\b", new_s, original, count=1, flags=re.IGNORECASE)
        if count > 0:
            return replaced
    return None


def _reverify_repaired_statement(
    *,
    corrected_statement: str,
    new_val: Optional[str],
    supporting_evidence: List[Dict[str, Any]],
) -> Tuple[bool, str]:
    """Deterministically verify that the repaired claim matches validated evidence without unverified fabrication."""
    if not supporting_evidence:
        return False, "UNVERIFIABLE"
    corr_lower = corrected_statement.lower()
    valid_evs = [
        ev for ev in supporting_evidence
        if ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"}
        and (ev.get("quotation") or ev.get("snippet"))
    ]
    if not valid_evs:
        return False, "UNVERIFIABLE"
    if new_val and str(new_val).strip().lower() in corr_lower:
        for ev in valid_evs:
            q_body = f"{ev.get('quotation') or ''} {ev.get('snippet') or ''} {ev.get('extracted_value') or ''}".lower()
            if str(new_val).strip().lower() in q_body:
                return True, "SUPPORTED"
    # General validated citation match (minimum 2 substantive entity/value tokens)
    tokens = {t for t in re.findall(r"[a-z0-9\.\$₹€£]{3,}", corr_lower)}
    for ev in valid_evs:
        ev_tokens = set(re.findall(r"[a-z0-9\.\$₹€£]{3,}", str(ev.get("quotation") or ev.get("snippet") or "").lower()))
        if len(tokens & ev_tokens) >= 2:
            return True, "SUPPORTED"
    return False, "UNVERIFIABLE"


async def repair_answer(
    *,
    answer_text: str,
    claims: List[Any],
    repair_mode: RepairMode = "suggest_corrections",
    llm_client: Any = None,
) -> Dict[str, Any]:
    """Compute evidence-backed RepairRecords and optional corrected_answer based on configured mode."""
    mode = repair_mode or "detection_only"
    records: List[RepairRecord] = []
    working_answer = answer_text or ""
    unresolved_notes: List[str] = []
    repaired_count = 0

    for idx, claim in enumerate(claims):
        c_dict = claim.model_dump() if hasattr(claim, "model_dump") else dict(claim)
        cid = str(c_dict.get("id") or f"c{idx + 1}")
        orig_text = str(c_dict.get("text") or "")
        canon = str(c_dict.get("canonical_verdict") or "").upper()
        verdict = str(c_dict.get("verdict") or "unverifiable").lower()

        is_broken = canon in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED"} or verdict == "contradicted"
        is_unresolved = canon in {"CONFLICTING", "UNVERIFIABLE"} or (not canon and verdict in {"partially_supported", "unverifiable"})

        if not is_broken and not is_unresolved:
            rec = RepairRecord(
                claim_id=cid,
                original_statement=orig_text,
                correction_status="no_change_needed",
                reverified=True,
                reverified_verdict=canon or "SUPPORTED",
            )
            records.append(rec)
            if hasattr(claim, "repair"):
                claim.repair = rec.model_dump()
            continue

        if is_unresolved:
            status_val = "human_review_required" if mode == "human_review" else ("blocked" if mode == "block_unsupported" else "unresolved")
            rec = RepairRecord(
                claim_id=cid,
                original_statement=orig_text,
                correction_status=status_val,  # type: ignore[arg-type]
                reverified=False,
                reverified_verdict=canon or "UNVERIFIABLE",
                notes="Claim remains unresolved due to conflicting or insufficient evidence.",
            )
            records.append(rec)
            unresolved_notes.append(f"[{cid}] {orig_text} ({canon or verdict})")
            if hasattr(claim, "repair"):
                claim.repair = rec.model_dump()
            continue

        # Claim is stale / contradicted / incorrect at origin -> gather grounded correction evidence
        evs = c_dict.get("evidence_items") or []
        contra_evs = [
            ev for ev in evs
            if ev.get("stance") in {"contradicts", "supersedes"}
            and ev.get("quote_validation_status") != "rejected_fabricated"
        ]
        if not contra_evs:
            # Fallback cleanly to legacy Source objects if evidence_items absent
            contra_evs = [
                {
                    "canonical_url": getattr(s, "url", None) if not isinstance(s, dict) else s.get("url"),
                    "quotation": getattr(s, "snippet", None) if not isinstance(s, dict) else s.get("snippet"),
                    "quote_validation_status": "matched_in_snippet_only" if (getattr(s, "snippet", None) if not isinstance(s, dict) else s.get("snippet")) else "unvalidated_no_content",
                    "effective_at": None,
                }
                for s in (c_dict.get("contradicting_sources") or c_dict.get("sources") or [])
            ]

        old_val = str(c_dict.get("claimed_value")) if c_dict.get("claimed_value") is not None else None
        new_val = None
        eff_date = (c_dict.get("temporal_state") or {}).get("effective_change_date")
        for ev in contra_evs:
            if ev.get("extracted_value") is not None:
                new_val = str(ev["extracted_value"])
            if not eff_date and ev.get("effective_at"):
                eff_date = ev["effective_at"]
            if new_val:
                break

        candidate_statement = None
        if contra_evs:
            candidate_statement = _substitute_claimed_value(orig_text, old_val, new_val)
            if not candidate_statement and c_dict.get("correction") and len(str(c_dict["correction"]).strip()) >= 8:
                # Only use claim.correction if grounded in valid evidence tokens
                cand = str(c_dict["correction"]).strip()
                reok, _ = _reverify_repaired_statement(corrected_statement=cand, new_val=new_val, supporting_evidence=contra_evs)
                if reok:
                    candidate_statement = cand

        if mode == "detection_only":
            status_val = "unresolved"
            reverified, rev_verdict = False, None
        elif mode == "human_review":
            status_val = "human_review_required"
            reverified, rev_verdict = False, None
        elif mode == "block_unsupported":
            status_val = "blocked"
            reverified, rev_verdict = False, None
            if orig_text and orig_text in working_answer:
                working_answer = working_answer.replace(orig_text, f"[BLOCKED UNSUPPORTED CLAIM: {cid}]", 1)
        elif candidate_statement:
            reverified, rev_verdict = _reverify_repaired_statement(
                corrected_statement=candidate_statement,
                new_val=new_val,
                supporting_evidence=contra_evs,
            )
            if not reverified:
                status_val = "unresolved"
                candidate_statement = None
            elif mode == "auto_repair":
                status_val = "repaired"
                repaired_count += 1
                citation_urls = [ev.get("canonical_url") or ev.get("original_url") for ev in contra_evs if ev.get("canonical_url") or ev.get("original_url")]
                cite_suffix = f" [Source: {citation_urls[0]}]" if citation_urls and citation_urls[0] not in working_answer else ""
                if orig_text in working_answer:
                    working_answer = working_answer.replace(orig_text, f"{candidate_statement.rstrip('.')}.{cite_suffix}".replace("..", "."), 1)
                else:
                    # Handle slight punctuation/split delta gracefully
                    stripped = orig_text.rstrip(" .!?")
                    if stripped and stripped in working_answer:
                        working_answer = working_answer.replace(stripped, candidate_statement.rstrip(".!?") + cite_suffix, 1)
                    else:
                        working_answer = f"{working_answer.rstrip()}\n- Correction: {candidate_statement}{cite_suffix}"
            else:
                status_val = "suggested"
        else:
            status_val = "unresolved"
            reverified, rev_verdict = False, None

        rec = RepairRecord(
            claim_id=cid,
            original_statement=orig_text,
            corrected_statement=candidate_statement,
            old_value=old_val,
            new_value=new_val,
            effective_change_date=eff_date,
            supporting_evidence=[
                {
                    "url": ev.get("canonical_url") or ev.get("original_url"),
                    "quotation": ev.get("quotation") or ev.get("snippet"),
                    "quote_validation_status": ev.get("quote_validation_status"),
                    "source_revision_id": ev.get("source_revision_id"),
                }
                for ev in contra_evs[:3]
            ],
            correction_status=status_val,  # type: ignore[arg-type]
            reverified=reverified,
            reverified_verdict=rev_verdict,
        )
        records.append(rec)
        if hasattr(claim, "repair"):
            claim.repair = rec.model_dump()
        if candidate_statement and hasattr(claim, "correction") and not getattr(claim, "correction", None):
            claim.correction = candidate_statement

    if mode == "auto_repair" and unresolved_notes:
        working_answer = f"{working_answer.rstrip()}\n\nUnresolved claims requiring confirmation: {'; '.join(unresolved_notes)}"

    return {
        "repair_mode": mode,
        "corrected_answer": working_answer if mode in {"auto_repair", "block_unsupported"} else None,
        "repaired_claims": repaired_count,
        "repair_records": [r.model_dump() for r in records],
    }
