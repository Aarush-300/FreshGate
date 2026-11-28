"""Source provenance, canonical URL normalization, entity-aware authority assessment, and independence grouping."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from core.schemas_v2 import SourceTypeV2


TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source", "spm",
}

REGULATORY_DOMAINS = (".gov", ".gov.uk", ".gov.in", "europa.eu", "eur-lex.europa.eu", "sec.gov", "fda.gov", "ftc.gov", "hhs.gov", "irs.gov", "supremecourt.gov")
RESEARCH_DOMAINS = ("arxiv.org", "nature.com", "science.org", "acm.org", "ieee.org", "nih.gov", "pubmed.ncbi.nlm.nih.gov", "nist.gov", "ietf.org", "w3.org", "peps.python.org", ".edu")
MAJOR_NEWS_DOMAINS = ("reuters.com", "apnews.com", "bloomberg.com", "ft.com", "wsj.com", "bbc.com", "bbc.co.uk", "nytimes.com", "techcrunch.com", "arstechnica.com", "theverge.com", "wired.com")
COMMUNITY_FORUM_DOMAINS = ("reddit.com", "quora.com", "stackoverflow.com", "medium.com", "substack.com", "linkedin.com", "x.com", "twitter.com", "youtube.com", "tiktok.com", "facebook.com")
PRESS_WIRE_PATTERNS = re.compile(r"(?i)\b(pr\s*newswire|business\s*wire|globenewswire|accesswire|ein\s*presswire|reuters\s*plus|via\s*ap)\b")


@dataclass
class AuthorityAssessment:
    canonical_url: str
    domain: str
    source_type: SourceTypeV2
    authority_tier: str  # primary, reputable_secondary, community, unknown
    authority_score: float
    is_primary: bool
    has_direct_authority: bool
    reasons: List[str]


def canonicalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        host = netloc[4:]
    else:
        host = netloc
    # Clean tracking query args while preserving semantic params
    filtered_q = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in TRACKING_QUERY_PARAMS]
    query = urlencode(sorted(filtered_q))
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((scheme, host, path, "", query, ""))


def extract_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _entity_matches_domain(domain: str, entities: Optional[List[str]]) -> bool:
    if not domain or not entities:
        return False
    domain_segments = [seg.lower() for seg in re.split(r"[\.-]+", domain) if seg]
    domain_core = domain_segments[0] if domain_segments else domain.lower()
    if domain_core in {"syndication", "wire", "pr", "mirror", "blog", "example"} or domain.endswith(".example.com"):
        return False
    for ent in entities:
        tokens = [
            t.lower()
            for t in re.findall(r"[A-Za-z0-9]{3,}", str(ent))
            if not t.isdigit() and any(ch.isalpha() for ch in t) and t.lower() not in {"the", "and", "inc", "corp", "ltd", "llc", "api", "app", "pro", "com", "org", "blog", "news"}
        ]
        for tok in tokens:
            if tok == domain_core or tok in domain_segments:
                return True
    return False


def assess_source_authority(
    *,
    url: str,
    title: Optional[str] = None,
    entities: Optional[List[str]] = None,
    content_text: Optional[str] = None,
    policy_preferred_domains: Optional[List[str]] = None,
) -> AuthorityAssessment:
    """Evaluate entity-aware primary authority rather than naively trusting domain popularity."""
    can_url = canonicalize_url(url)
    domain = extract_domain(can_url)
    reasons: List[str] = []
    preferred = {d.lower().lstrip("www.") for d in (policy_preferred_domains or []) if d}
    path_lower = urlparse(can_url).path.lower()

    if any(domain == r.lstrip(".") or domain.endswith(r) for r in REGULATORY_DOMAINS):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="regulatory",
            authority_tier="primary",
            authority_score=0.96,
            is_primary=True,
            has_direct_authority=True,
            reasons=["Government or regulatory domain"],
        )

    if any(domain == r or domain.endswith(f".{r}") or domain.endswith(r) for r in RESEARCH_DOMAINS):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="research_paper",
            authority_tier="primary",
            authority_score=0.92,
            is_primary=True,
            has_direct_authority=True,
            reasons=["Official standards, academic, or research repository"],
        )

    if (
        domain.startswith(("community.", "answers."))
        or "/answers/questions/" in path_lower
        or "/questions/" in path_lower
    ):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="forum_community",
            authority_tier="community",
            authority_score=0.40,
            is_primary=False,
            has_direct_authority=False,
            reasons=["User-generated Q&A / community support thread"],
        )

    entity_match = _entity_matches_domain(domain, entities)
    in_preferred = any(domain == p or domain.endswith(f".{p}") for p in preferred)
    is_docs_sub = domain.startswith(("docs.", "developer.", "developers.", "platform.", "help.", "support.", "status.")) or any(
        seg in path_lower for seg in ("/docs", "/pricing", "/changelog", "/release", "/releases", "/blog/", "/legal", "/terms")
    )

    if entity_match or in_preferred:
        score = 0.94 if is_docs_sub else 0.89
        stype: SourceTypeV2 = "primary_docs" if is_docs_sub else "primary_official"
        if entity_match:
            reasons.append("Domain matches claim subject entity")
        if in_preferred:
            reasons.append("Matches policy preferred/allowed authoritative domain")
        if is_docs_sub:
            reasons.append("Official documentation, pricing, or release path")
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type=stype,
            authority_tier="primary",
            authority_score=score,
            is_primary=True,
            has_direct_authority=True,
            reasons=reasons,
        )

    if domain in {"prnewswire.com", "businesswire.com", "globenewswire.com", "accesswire.com", "einpresswire.com"} or (
        content_text and PRESS_WIRE_PATTERNS.search(content_text)
    ):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="press_wire",
            authority_tier="reputable_secondary",
            authority_score=0.45,
            is_primary=False,
            has_direct_authority=False,
            reasons=["Press release distribution wire / syndicated copy"],
        )

    if any(domain == d or domain.endswith(f".{d}") for d in MAJOR_NEWS_DOMAINS):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="news_major",
            authority_tier="reputable_secondary",
            authority_score=0.78,
            is_primary=False,
            has_direct_authority=False,
            reasons=["Major journalistic publication (secondary source)"],
        )

    if any(domain == d or domain.endswith(f".{d}") for d in COMMUNITY_FORUM_DOMAINS):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="forum_community",
            authority_tier="community",
            authority_score=0.35,
            is_primary=False,
            has_direct_authority=False,
            reasons=["User-generated / community forum or self-published platform"],
        )

    if domain.endswith("wikipedia.org"):
        return AuthorityAssessment(
            canonical_url=can_url,
            domain=domain,
            source_type="aggregator",
            authority_tier="reputable_secondary",
            authority_score=0.68,
            is_primary=False,
            has_direct_authority=False,
            reasons=["Encyclopedic aggregator (secondary source)"],
        )

    return AuthorityAssessment(
        canonical_url=can_url,
        domain=domain,
        source_type="secondary_analysis",
        authority_tier="unknown",
        authority_score=0.55,
        is_primary=False,
        has_direct_authority=False,
        reasons=["Unverified third-party web source"],
    )


def _shingle_signature(text: str) -> str:
    """Normalized structural signature robust to minor framing differences across syndicated articles."""
    clean = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    words = [w for w in clean.split() if len(w) >= 3]
    if len(words) < 8:
        return hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest()[:16]
    shingles = sorted({" ".join(words[i : i + 4]) for i in range(min(40, len(words) - 3))})
    top_slice = "|".join(shingles[:12])
    return hashlib.sha256(top_slice.encode("utf-8")).hexdigest()[:16]


def assign_independence_groups(evidence_rows: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Group canonical duplicates, mirrors, and wire syndications so duplicate pages count once.

    Returns mapping: group_id -> [evidence_ids] and populates 'independence_group_id' in-place.
    """
    groups: Dict[str, List[str]] = {}
    seen_shingle_to_group: Dict[str, str] = {}
    seen_url_to_group: Dict[str, str] = {}

    for idx, row in enumerate(evidence_rows):
        ev_id = str(row.get("evidence_id") or f"ev-{idx}")
        can_url = canonicalize_url(str(row.get("canonical_url") or row.get("original_url") or ""))
        body = str(row.get("quotation") or row.get("snippet") or row.get("content_text") or "")
        body_norm = re.sub(r"\s+", " ", body.strip().lower())
        wire_match = PRESS_WIRE_PATTERNS.search(body)
        shingle_sig = _shingle_signature(body_norm) if len(body_norm) >= 40 else ""

        group_id: Optional[str] = None
        if can_url and can_url in seen_url_to_group:
            group_id = seen_url_to_group[can_url]
        elif shingle_sig and shingle_sig in seen_shingle_to_group:
            group_id = seen_shingle_to_group[shingle_sig]
        elif wire_match:
            wire_key = hashlib.sha256(f"wire:{wire_match.group(1).lower()}:{shingle_sig or body_norm[:80]}".encode("utf-8")).hexdigest()[:16]
            group_id = f"grp-wire-{wire_key}"
        else:
            raw_key = shingle_sig or hashlib.sha256((can_url or ev_id).encode("utf-8")).hexdigest()[:16]
            group_id = f"grp-{raw_key}"

        if can_url:
            seen_url_to_group[can_url] = group_id
        if shingle_sig:
            seen_shingle_to_group[shingle_sig] = group_id

        row["independence_group_id"] = group_id
        groups.setdefault(group_id, []).append(ev_id)

    return groups


def count_independent_sources(evidence_items: Iterable[Dict[str, Any]], stance: Optional[str] = None) -> int:
    seen: Set[str] = set()
    for ev in evidence_items:
        if stance is not None and ev.get("stance") != stance:
            continue
        gid = ev.get("independence_group_id") or ev.get("canonical_url") or ev.get("evidence_id")
        if gid:
            seen.add(str(gid))
    return len(seen)
