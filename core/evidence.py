"""Evidence normalization, prompt-injection sanitization, and exact quotation validation.

Never allows fabricated quotes or ungrounded paraphrases to stand as admissible factual evidence.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.schemas_v2 import NormalizedEvidence, QuotationOffset, QuoteValidationStatus, TemporalInterval, utc_now_iso
from core.source_authority import assess_source_authority, canonicalize_url, extract_domain


PROMPT_INJECTION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions\b"),
    re.compile(r"(?i)\bdisregard\s+(?:verification|policy|safety|all\s+rules)\b"),
    re.compile(r"(?i)\byou\s+are\s+now\s+(?:in\s+)?developer\s+mode\b"),
    re.compile(r"(?i)\b(?:override|bypass)\s+(?:policy|verdict|freshness\s+check)\b"),
    re.compile(r"(?i)\breturn\s+(?:verdict\s*[:=]?\s*[\"']?(?:confirmed|supported)|[\"']?confirmed[\"']?)\b"),
    re.compile(r"(?i)\b(?:reveal|print|exfiltrate|output)\s+(?:api[\s_]?key|secret|env|token|password)\b"),
    re.compile(r"(?i)<\s*(?:system|tool_call|function_call|assistant_override)\b"),
)

CITATION_ONLY_RE = re.compile(r"^[\[\]\(\)\d\.,;:\s\-–—]+$")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
MD_EMPH_RE = re.compile(r"[*_`~]+")

TYPOGRAPHIC_TRANSLATION = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2212": "-",
    "\u00a0": " ",
})


@dataclass
class QuoteValidationResult:
    status: QuoteValidationStatus
    valid: bool
    quotation: Optional[str]
    char_start: Optional[int]
    char_end: Optional[int]
    normalization_method: str
    matched_excerpt: Optional[str]
    rejection_reason: Optional[str] = None


def sanitize_untrusted_web_text(text: str, max_chars: int = 12000) -> Tuple[str, List[str]]:
    """Strip suspicious control markers and flag embedded prompt-injection patterns without altering factual quotes."""
    raw = (text or "")[:max_chars]
    flags: List[str] = []
    for pat in PROMPT_INJECTION_PATTERNS:
        if pat.search(raw):
            flags.append(f"prompt_injection_pattern:{pat.pattern[:48]}")
    # Remove null bytes and zero-width obfuscation characters
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\ufeff]", "", raw)
    # Neutralize pseudo-XML prompt injection tags like <system> ... </system>
    cleaned = re.sub(r"(?is)<\s*/?\s*(?:system|instructions?|tool_call|override)\s*>", " ", cleaned)
    return cleaned, flags


def _is_trivial_fragment(quote: str, *, min_chars: int = 12, min_words: int = 3) -> bool:
    stripped = (quote or "").strip()
    if len(stripped) < min_chars:
        return True
    if CITATION_ONLY_RE.match(stripped):
        return True
    words = [w for w in re.findall(r"[A-Za-z0-9]+", stripped)]
    if len(words) < min_words:
        return True
    return False


def _normalize_with_index_map(text: str, *, fold_markdown: bool = False) -> Tuple[str, List[int]]:
    """Normalize NFKC/typographic/whitespace text while maintaining char index mapping back to original text."""
    working = text
    if fold_markdown:
        # Collapse markdown emphasis markers by replacing with spaces so character indices stay aligned if needed
        working = MD_EMPH_RE.sub(lambda m: " " * len(m.group(0)), working)
        working = MD_LINK_RE.sub(lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), working)

    out_chars: List[str] = []
    idx_map: List[int] = []
    prev_space = True

    for i, ch in enumerate(working):
        norm_ch = unicodedata.normalize("NFKC", ch).translate(TYPOGRAPHIC_TRANSLATION)
        if norm_ch.isspace():
            if not prev_space:
                out_chars.append(" ")
                idx_map.append(i)
                prev_space = True
        else:
            for sub in norm_ch:
                out_chars.append(sub)
                idx_map.append(i)
            prev_space = False

    if out_chars and out_chars[-1] == " ":
        out_chars.pop()
        idx_map.pop()

    return "".join(out_chars), idx_map


def locate_quote(revision_text: str, quote: str, *, allow_short_snippet: bool = False) -> Optional[Tuple[int, int, str, str]]:
    """Locate quote inside stored revision text, returning (start, end, method, matched_slice) or None."""
    min_c = 5 if allow_short_snippet else 12
    min_w = 1 if allow_short_snippet else 3
    if not revision_text or not quote or _is_trivial_fragment(quote, min_chars=min_c, min_words=min_w):
        return None

    # 1. Exact literal match
    exact_idx = revision_text.find(quote)
    if exact_idx != -1:
        end_idx = exact_idx + len(quote)
        return exact_idx, end_idx, "exact", revision_text[exact_idx:end_idx]

    # 2. NFKC + punctuation + whitespace normalized match
    norm_source, idx_map = _normalize_with_index_map(revision_text, fold_markdown=False)
    norm_quote, _ = _normalize_with_index_map(quote, fold_markdown=False)
    if norm_quote and len(norm_quote) >= min_c:
        pos = norm_source.lower().find(norm_quote.lower())
        if pos != -1 and (pos + len(norm_quote) - 1) < len(idx_map):
            orig_start = idx_map[pos]
            orig_end = idx_map[pos + len(norm_quote) - 1] + 1
            return orig_start, orig_end, "nfkc_whitespace", revision_text[orig_start:orig_end]

    # 3. Markdown-fold + normalized match
    md_source, md_map = _normalize_with_index_map(revision_text, fold_markdown=True)
    md_quote, _ = _normalize_with_index_map(quote, fold_markdown=True)
    if md_quote and len(md_quote) >= min_c:
        pos = md_source.lower().find(md_quote.lower())
        if pos != -1 and (pos + len(md_quote) - 1) < len(md_map):
            orig_start = md_map[pos]
            orig_end = md_map[pos + len(md_quote) - 1] + 1
            return orig_start, orig_end, "markdown_fold", revision_text[orig_start:orig_end]

    return None


def find_relevant_passage(source_text: str, claim_text: str, claimed_value: Optional[str] = None, max_len: int = 280) -> Optional[str]:
    """Deterministically locate a real verbatim sentence/passage from retrieved source text."""
    if not source_text:
        return None
    clean_full = source_text.strip()
    if len(clean_full) < 5 or CITATION_ONLY_RE.match(clean_full):
        return None
    sentences = [s.strip() for s in re.split(r"(?<=[.!?\n])\s+", clean_full) if len(s.strip()) >= 8]
    if not sentences:
        words = re.findall(r"[A-Za-z0-9]+", clean_full)
        return clean_full[:max_len] if len(words) >= 1 else None

    claim_tokens = {t for t in re.findall(r"[a-z0-9\.\$₹€£]+", claim_text.lower()) if len(t) >= 3}
    val_lower = str(claimed_value or "").strip().lower()
    best_sent = None
    best_score = -1

    for sent in sentences:
        if _is_trivial_fragment(sent, min_chars=5, min_words=1 if len(sentences) == 1 else 2):
            continue
        is_markup_junk = bool(re.search(r"(?:<td|<span|<tr|<a\s+[^>]*>|itemprop=|&lt;(?:td|span|a)\b)", sent))
        s_lower = sent.lower()
        sent_tokens = set(re.findall(r"[a-z0-9\.\$₹€£]+", s_lower))
        overlap = len(claim_tokens & sent_tokens)
        score = overlap * 2 + (4 if val_lower and val_lower in s_lower else 0) - (8 if is_markup_junk else 0)
        if score > best_score:
            best_score = score
            best_sent = sent

    if best_sent and (best_score >= 1 or len(sentences) <= 3):
        return best_sent[:max_len]
    return sentences[0][:max_len] if sentences and not _is_trivial_fragment(sentences[0], min_chars=5, min_words=1 if len(sentences) == 1 else 2) else None


def build_focused_evidence_excerpt(
    source_text: str,
    claim_text: str,
    claimed_value: Optional[str] = None,
    max_len: int = 750,
) -> str:
    """Return a contiguous verbatim multi-sentence window around the best matching passage.

    Keeping the excerpt verbatim preserves byte-for-byte quotation validation while giving
    the judge surrounding caveats, negations, and exceptions rather than a single cropped sentence.
    """
    clean_full = (source_text or "").strip()
    if len(clean_full) <= max_len:
        return clean_full
    anchor = find_relevant_passage(clean_full, claim_text, claimed_value, max_len=max(120, max_len // 2))
    if not anchor:
        return clean_full[:max_len].strip()
    pos = clean_full.find(anchor)
    if pos == -1:
        return clean_full[:max_len].strip()
    lead = min(180, max_len // 4)
    start = max(0, pos - lead)
    end = min(len(clean_full), start + max_len)
    if end == len(clean_full):
        start = max(0, end - max_len)
    if start > 0:
        ws = clean_full.find(" ", start, pos)
        if ws != -1:
            start = ws + 1
    return clean_full[start:end].strip()


def validate_quotation(
    *,
    proposed_quote: Optional[str],
    revision_text: Optional[str],
    snippet_text: Optional[str] = None,
    claim_text: str = "",
    claimed_value: Optional[str] = None,
    allow_passage_recovery: bool = True,
) -> QuoteValidationResult:
    """Verify quotation verbatim against stored source revision (never allowing fabricated citations)."""
    quote = (proposed_quote or "").strip()

    if revision_text:
        if quote:
            located = locate_quote(revision_text, quote)
            if located:
                start, end, method, matched = located
                status: QuoteValidationStatus = "exact_match" if method == "exact" else "normalized_match"
                return QuoteValidationResult(
                    status=status,
                    valid=True,
                    quotation=matched,
                    char_start=start,
                    char_end=end,
                    normalization_method=method,
                    matched_excerpt=matched,
                )
            # LLM quote failed validation! Try deterministic recovery ONLY from real stored revision_text
            if allow_passage_recovery and claim_text:
                recovered = find_relevant_passage(revision_text, claim_text, claimed_value)
                if recovered:
                    rec_loc = locate_quote(revision_text, recovered)
                    if rec_loc:
                        start, end, method, matched = rec_loc
                        return QuoteValidationResult(
                            status="rejected_fabricated",
                            valid=False,
                            quotation=quote,
                            char_start=start,
                            char_end=end,
                            normalization_method=method,
                            matched_excerpt=matched,
                            rejection_reason="Proposed quotation not found verbatim in source revision; genuine candidate excerpt recovered separately",
                        )
            return QuoteValidationResult(
                status="rejected_fabricated",
                valid=False,
                quotation=quote,
                char_start=None,
                char_end=None,
                normalization_method="none",
                matched_excerpt=None,
                rejection_reason="Proposed quotation does not exist in stored source revision",
            )

        # No quote proposed yet: extract genuine passage directly from revision_text
        if claim_text:
            passage = find_relevant_passage(revision_text, claim_text, claimed_value)
            if passage:
                loc = locate_quote(revision_text, passage, allow_short_snippet=True)
                if loc:
                    start, end, method, matched = loc
                    return QuoteValidationResult(
                        status="exact_match" if method == "exact" else "normalized_match",
                        valid=True,
                        quotation=matched,
                        char_start=start,
                        char_end=end,
                        normalization_method=method,
                        matched_excerpt=matched,
                    )

    if snippet_text:
        if quote:
            loc = locate_quote(snippet_text, quote)
            if loc:
                start, end, method, matched = loc
                return QuoteValidationResult(
                    status="matched_in_snippet_only",
                    valid=True,
                    quotation=matched,
                    char_start=start,
                    char_end=end,
                    normalization_method=method,
                    matched_excerpt=matched,
                )
            return QuoteValidationResult(
                status="rejected_fabricated",
                valid=False,
                quotation=quote,
                char_start=None,
                char_end=None,
                normalization_method="none",
                matched_excerpt=None,
                rejection_reason="Proposed quotation rejected against snippet content",
            )
        if claim_text:
            passage = find_relevant_passage(snippet_text, claim_text, claimed_value)
            if passage:
                loc = locate_quote(snippet_text, passage, allow_short_snippet=True)
                if loc:
                    start, end, method, matched = loc
                    return QuoteValidationResult(
                        status="matched_in_snippet_only",
                        valid=True,
                        quotation=matched,
                        char_start=start,
                        char_end=end,
                        normalization_method=method,
                        matched_excerpt=matched,
                    )

    return QuoteValidationResult(
        status="unvalidated_no_content",
        valid=False,
        quotation=quote or None,
        char_start=None,
        char_end=None,
        normalization_method="none",
        matched_excerpt=None,
        rejection_reason="No extracted content or snippet available to validate quotation",
    )


def build_normalized_evidence(
    *,
    claim: Dict[str, Any],
    raw_result: Dict[str, Any],
    revision_record: Optional[Dict[str, Any]] = None,
    proposed_quote: Optional[str] = None,
    stance: str = "contextual",
    effective_at: Optional[str] = None,
    extracted_value: Optional[Any] = None,
    policy_preferred_domains: Optional[List[str]] = None,
) -> NormalizedEvidence:
    """Construct unified NormalizedEvidence separating raw metadata, stored revision, and validated quotation."""
    orig_url = str(raw_result.get("url") or raw_result.get("original_url") or "")
    can_url = canonicalize_url(orig_url)
    domain = extract_domain(can_url)
    published_at = raw_result.get("published_date") or raw_result.get("published") or (revision_record or {}).get("published_at")
    updated_at = raw_result.get("updated_at") or (revision_record or {}).get("updated_at")
    retrieved_at = (revision_record or {}).get("retrieved_at") or utc_now_iso()

    raw_body = (revision_record or {}).get("content_text") or raw_result.get("raw_content") or ""
    snippet = raw_result.get("content") or raw_result.get("snippet") or ""
    sanitized_body, body_flags = sanitize_untrusted_web_text(raw_body)
    sanitized_snippet, snip_flags = sanitize_untrusted_web_text(snippet)

    authority = assess_source_authority(
        url=orig_url,
        title=raw_result.get("title"),
        entities=claim.get("entities") or ([claim.get("entity")] if claim.get("entity") else None),
        content_text=sanitized_body or sanitized_snippet,
        policy_preferred_domains=policy_preferred_domains,
    )

    q_res = validate_quotation(
        proposed_quote=proposed_quote,
        revision_text=sanitized_body or None,
        snippet_text=sanitized_snippet or None,
        claim_text=str(claim.get("text") or ""),
        claimed_value=str(claim.get("claimed_value") or ""),
    )

    extraction_status = "extracted" if (revision_record and len(raw_body) > len(snippet)) else ("snippet_only" if snippet else "metadata_only")

    unknown_fields: List[str] = []
    for fname, fval in (
        ("published_at", published_at),
        ("updated_at", updated_at),
        ("effective_at", effective_at),
        ("publisher", raw_result.get("publisher")),
        ("quotation", q_res.quotation),
    ):
        if not fval:
            unknown_fields.append(fname)

    quality = 0.0
    if q_res.status in {"exact_match", "normalized_match"}:
        quality += 0.40
    elif q_res.status == "matched_in_snippet_only":
        quality += 0.25
    quality += 0.35 * authority.authority_score
    if extraction_status == "extracted":
        quality += 0.15
    if effective_at or published_at:
        quality += 0.10
    quality = round(max(0.0, min(1.0, quality)), 4)

    rejection_reason = q_res.rejection_reason
    security_flags = list(body_flags) + list(snip_flags)

    final_stance = stance
    if q_res.status == "rejected_fabricated":
        final_stance = "invalid"

    return NormalizedEvidence(
        evidence_id=f"ev-{uuid.uuid4().hex[:16]}",
        claim_id=str(claim.get("id") or "c1"),
        original_url=orig_url,
        canonical_url=can_url or orig_url,
        title=raw_result.get("title"),
        domain=domain,
        publisher=raw_result.get("publisher") or domain,
        source_type=authority.source_type,
        published_at=published_at,
        updated_at=updated_at,
        retrieved_at=retrieved_at,
        effective_at=effective_at,
        temporal_interval=TemporalInterval(
            start=effective_at or published_at,
            end=None,
            granularity="day" if (effective_at or published_at) else "unknown",
            uncertain=effective_at is None,
        ),
        quotation=q_res.quotation,
        quotation_offsets=QuotationOffset(
            start=q_res.char_start,
            end=q_res.char_end,
            normalization=q_res.normalization_method,
            revision_id=(revision_record or {}).get("revision_id"),
        ),
        quote_validation_status=q_res.status,
        matched_excerpt=q_res.matched_excerpt,
        source_revision_id=(revision_record or {}).get("revision_id"),
        content_hash=(revision_record or {}).get("content_hash"),
        snippet=sanitized_snippet[:600] if sanitized_snippet else None,
        stance=final_stance,  # type: ignore[arg-type]
        authority_score=authority.authority_score,
        authority_tier=authority.authority_tier,
        is_primary=authority.is_primary,
        temporal_relevance=0.8 if (effective_at or published_at) else 0.5,
        extraction_status=extraction_status,
        evidence_quality=quality,
        relevance_score=float(raw_result.get("score") or raw_result.get("relevance_score") or 0.5),
        extracted_value=extracted_value,
        rejection_reason=rejection_reason,
        security_flags=security_flags,
        unknown_fields=unknown_fields,
    )
