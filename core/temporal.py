"""Five-clock temporal reasoning engine for FreshGate 2.0.

Strictly separates:
1. answer_generated_at  (when AI generated the claim)
2. published_at         (when a source document was published; NEVER treated as effective_at)
3. updated_at           (when a source document was modified)
4. effective_at         (when the real-world fact actually took effect or changed, ONLY from evidence text)
5. retrieved_at         (when FreshGate fetched the evidence)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from core.schemas_v2 import TemporalInterval

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}

EFFECTIVE_CUE_RE = re.compile(
    r"(?i)(?:effective(?:\s+as\s+of|\s+from|\s+date)?|took\s+effect(?:\s+on)?|since|as\s+of|starting|released(?:\s+on)?|launched(?:\s+on)?|changed(?:\s+on)?|updated\s+on|deprecated(?:\s+on|\s+in)?|end[\s-]of[\s-]life(?:\s+on)?)\s*[:\-]?\s*([A-Z][a-z]+\s+\d{1,2},?\s+\d{4}|[A-Z][a-z]+\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{4})"
)
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
MONTH_DAY_YEAR_RE = re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+(\d{1,2}),?\s+(\d{4})\b", re.IGNORECASE)
MONTH_YEAR_RE = re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+(\d{4})\b", re.IGNORECASE)
YEAR_ONLY_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
TRANSITION_TEXT_RE = re.compile(
    r"(?i)\b(previously|formerly|used\s+to\s+(?:be|cost)|raised\s+(?:from|to)|increased\s+from|dropped\s+from|replaced\s+by|superseded\s+by|succeeded\s+by|deprecated\s+in\s+favor\s+of|retired\s+in|changed\s+from|step(?:ped|s|ping)\s+down|resigned|resigns|resignation|departed|departing|no\s+longer|end[\s-]of[\s-]life|reached\s+end\s+of\s+life|ex-[A-Za-z0-9]+|former\s+(?:ceo|chief\s+executive|president))\b"
)


@dataclass
class TemporalAnalysisResult:
    answer_generated_at: Optional[str]
    original_correctness: str  # correct | incorrect | unknown
    current_state: str  # supported | contradicted | conflicting | unknown
    material_transition_established: bool
    effective_change_date: Optional[str]
    effective_interval: TemporalInterval
    is_historical_fact: bool
    clocks_observed: Dict[str, Any]
    rationale: str


def parse_flexible_datetime(raw: Optional[str]) -> Optional[Tuple[datetime, str]]:
    """Parse date/timestamp cleanly preserving precision granularity without inventing days/months."""
    s = (raw or "").strip()
    if not s:
        return None
    m = ISO_DATE_RE.search(s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return dt, "day"
        except ValueError:
            pass
    m = MONTH_DAY_YEAR_RE.search(s)
    if m:
        mon = MONTHS.get(m.group(1).lower())
        if mon:
            try:
                dt = datetime(int(m.group(3)), mon, int(m.group(2)), tzinfo=timezone.utc)
                return dt, "day"
            except ValueError:
                pass
    m = MONTH_YEAR_RE.search(s)
    if m:
        mon = MONTHS.get(m.group(1).lower())
        if mon:
            dt = datetime(int(m.group(2)), mon, 1, tzinfo=timezone.utc)
            return dt, "month"
    m = YEAR_ONLY_RE.search(s)
    if m:
        dt = datetime(int(m.group(1)), 1, 1, tzinfo=timezone.utc)
        return dt, "year"
    return None


def extract_effective_date_from_text(text: Optional[str]) -> Tuple[Optional[str], TemporalInterval]:
    """Extract effective date/interval ONLY from explicit temporal text (never copy published_at!)."""
    body = (text or "").strip()
    if not body:
        return None, TemporalInterval(granularity="unknown", uncertain=True)

    # Prefer explicit effective/change cue
    cm = EFFECTIVE_CUE_RE.search(body)
    candidate_str = cm.group(1) if cm else body
    parsed = parse_flexible_datetime(candidate_str)
    if not parsed and cm:
        parsed = parse_flexible_datetime(body)
    if not parsed:
        return None, TemporalInterval(granularity="unknown", uncertain=True)

    dt, granularity = parsed
    if granularity == "day":
        iso = dt.strftime("%Y-%m-%d")
        return iso, TemporalInterval(start=iso, end=iso, granularity="day", uncertain=False)
    if granularity == "month":
        ym = dt.strftime("%Y-%m")
        return ym, TemporalInterval(start=f"{ym}-01", end=None, granularity="month", uncertain=True)
    y = dt.strftime("%Y")
    return y, TemporalInterval(start=f"{y}-01-01", end=f"{y}-12-31", granularity="year", uncertain=True)


def compare_dates_granularity_aware(date_a: Optional[str], date_b: Optional[str]) -> Optional[int]:
    """Return -1 if a < b, 1 if a > b, 0 if same/overlapping granularity, None if incomparable."""
    pa = parse_flexible_datetime(date_a)
    pb = parse_flexible_datetime(date_b)
    if not pa or not pb:
        return None
    da, ga = pa
    db, gb = pb
    if ga == "year" or gb == "year":
        if da.year < db.year:
            return -1
        if da.year > db.year:
            return 1
        return 0
    if ga == "month" or gb == "month":
        ta, tb = (da.year, da.month), (db.year, db.month)
        return -1 if ta < tb else (1 if ta > tb else 0)
    if da.date() < db.date():
        return -1
    if da.date() > db.date():
        return 1
    return 0


def analyze_temporal_state(
    *,
    claim: Dict[str, Any],
    evidence_items: List[Dict[str, Any]],
    answer_generated_at: Optional[str] = None,
) -> TemporalAnalysisResult:
    """Evaluate historical origin correctness vs current state vs material transition across 5 clocks."""
    gen_at = answer_generated_at or claim.get("answer_generated_at")
    gen_parsed = parse_flexible_datetime(gen_at)
    claim_text = str(claim.get("text") or "")
    volatility = str(claim.get("volatility_class") or "moderately_volatile")

    is_historical_fact = (
        volatility == "static"
        and bool(re.search(r"(?i)\b(in\s+(?:19|20)\d{2}|was\s+(?:founded|released|signed|enacted|born)|historically)\b", claim_text))
        and not re.search(r"(?i)\b(currently|today|now|latest)\b", claim_text)
    )

    admissible = [ev for ev in evidence_items if ev.get("stance") != "invalid" and ev.get("quote_validation_status") != "rejected_fabricated"]
    supporting = [ev for ev in admissible if ev.get("stance") == "supports"]
    contradicting = [ev for ev in admissible if ev.get("stance") in {"contradicts", "supersedes"}]

    # Separate effective dates extracted from evidence quotations vs publication/retrieval metadata
    effective_dates: List[Tuple[str, TemporalInterval, str]] = []
    clocks_observed: Dict[str, Any] = {
        "answer_generated_at": gen_at,
        "published_dates": sorted({str(ev["published_at"]) for ev in admissible if ev.get("published_at")}),
        "updated_dates": sorted({str(ev["updated_at"]) for ev in admissible if ev.get("updated_at")}),
        "retrieved_dates": sorted({str(ev["retrieved_at"]) for ev in admissible if ev.get("retrieved_at")}),
        "effective_dates": [],
    }

    has_explicit_transition_cue = False
    for ev in contradicting + supporting:
        quote_text = str(ev.get("quotation") or ev.get("snippet") or "")
        if TRANSITION_TEXT_RE.search(quote_text):
            has_explicit_transition_cue = True
        eff = ev.get("effective_at")
        interval = TemporalInterval(granularity="unknown", uncertain=True)
        if not eff and quote_text:
            eff, interval = extract_effective_date_from_text(quote_text)
        elif eff:
            _, interval = extract_effective_date_from_text(f"effective {eff}")
        if eff:
            effective_dates.append((eff, interval, str(ev.get("stance") or "")))
            clocks_observed["effective_dates"].append({"effective_at": eff, "stance": ev.get("stance"), "uncertain": interval.uncertain})

    # Determine current state summary
    if supporting and not contradicting:
        current_state = "supported"
    elif contradicting and not supporting:
        current_state = "contradicted"
    elif supporting and contradicting:
        # Check if contradiction explicitly supersedes support (e.g. "previously X, now Y" or newer effective date)
        if any(ev.get("stance") == "supersedes" for ev in contradicting) or has_explicit_transition_cue:
            current_state = "contradicted"
        else:
            current_state = "conflicting"
    else:
        current_state = "unknown"

    # Determine original_correctness and material_transition_established
    effective_change_date: Optional[str] = None
    effective_interval = TemporalInterval(granularity="unknown", uncertain=True)
    for eff, itv, st in effective_dates:
        if st in {"contradicts", "supersedes"}:
            effective_change_date = eff
            effective_interval = itv
            break

    original_correctness = "unknown"
    material_transition = False
    rationale_parts: List[str] = []

    # Case A: We have explicit contradicting/superseding evidence with explicit transition wording ("previously X, changed to Y")
    if contradicting and (
        any(ev.get("stance") == "supersedes" for ev in contradicting)
        or (supporting and any(ev.get("published_at") for ev in supporting) and has_explicit_transition_cue)
    ):
        original_correctness = "correct"
        material_transition = True
        rationale_parts.append("Evidence establishes historical state aligned with the claim prior to a documented transition.")
    elif contradicting and gen_parsed and effective_change_date:
        cmp_res = compare_dates_granularity_aware(effective_change_date, gen_at)
        if cmp_res == 1:
            # Fact changed STRICTLY AFTER answer_generated_at -> was correct at origin unless early contradicting evidence exists
            original_correctness = "correct"
            material_transition = True
            rationale_parts.append(f"Change effective date ({effective_change_date}) occurred after answer generation ({gen_at}).")
        elif cmp_res == -1:
            # Fact ALREADY changed or took opposite value STRICTLY BEFORE answer_generated_at -> wrong when generated!
            original_correctness = "incorrect"
            material_transition = False
            rationale_parts.append(f"Contrary state was already effective ({effective_change_date}) before answer generation ({gen_at}).")
        else:
            # Same day/month/year boundary -> check if explicit prior support exists
            if supporting:
                original_correctness = "correct"
                material_transition = True
                rationale_parts.append("Prior historical support observed around boundary of effective change.")
            else:
                original_correctness = "unknown"
                rationale_parts.append("Effective change fell within same coarse boundary as generation date.")
    elif contradicting and has_explicit_transition_cue and not gen_at:
        original_correctness = "correct"
        material_transition = True
        rationale_parts.append("Evidence text explicitly documents a transition from the claimed prior value.")
    elif contradicting and is_historical_fact:
        original_correctness = "incorrect"
        rationale_parts.append("Static/historical fact contradicted by evidence.")
    elif contradicting and not supporting:
        # Check whether contradicting evidence clearly describes pre-generation state (historical anchor mismatch)
        contradict_eff_dates = [eff for eff, _, st in effective_dates if st in {"contradicts", "supersedes"}]
        if gen_at and contradict_eff_dates:
            earliest_contra = sorted(contradict_eff_dates)[0]
            if compare_dates_granularity_aware(earliest_contra, gen_at) == -1:
                original_correctness = "incorrect"
                rationale_parts.append(f"Pre-existing state effective {earliest_contra} predates generated_at {gen_at}.")
        if original_correctness == "unknown" and supporting == [] and not gen_at:
            # Without historical evidence or generation date, never fabricate staleness vs origin error!
            rationale_parts.append("Current contradiction established, but historical correctness at generation time cannot be verified.")
    elif supporting and not contradicting:
        original_correctness = "correct"
        rationale_parts.append("Claim is supported without credible contradicting transition.")

    # Never mark historical/static fact stale purely on old publication_at
    if not effective_change_date and clocks_observed["published_dates"] and not contradicting:
        rationale_parts.append("Old publication timestamps do not invalidate static or unchanging facts.")

    return TemporalAnalysisResult(
        answer_generated_at=gen_at,
        original_correctness=original_correctness,
        current_state=current_state,
        material_transition_established=material_transition,
        effective_change_date=effective_change_date,
        effective_interval=effective_interval,
        is_historical_fact=is_historical_fact,
        clocks_observed=clocks_observed,
        rationale=" ".join(rationale_parts) or "Temporal state analyzed across available clocks.",
    )
