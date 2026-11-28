"""Classify a retrieved passage against the complete claim when remote judging fails."""
from functools import lru_cache
from pathlib import Path
import re
import threading
from datetime import datetime
from urllib.parse import urlsplit

from core.evidence import find_relevant_passage

MODEL_REVISION = "2a4f614a701367a02d51389039afc998faeda637"
MODEL_DIR = Path(__file__).resolve().parents[1] / ".freshgate-models" / MODEL_REVISION
_load_lock = threading.Lock()
_NUMBER_WORDS = set("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())


def _day(value):
    for fmt in ("%B %d, %Y", "%d %B %Y", "%Y-%m-%d", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _lifecycle_passage(text, body, url):
    """Turn a matched table row into a premise; the classifier evaluates the full claim."""
    if "|" not in body:
        return None
    words = text.casefold()
    dates = re.findall(r"[A-Za-z]+ \d{1,2}, \d{4}|\d{1,2} [A-Za-z]+ \d{4}|\d{4}-\d{2}-\d{2}", text)
    if len(dates) != 1 or not (as_of := _day(dates[0])):
        return None
    headers = []
    for line in body.splitlines():
        if "|" not in line:
            if not re.fullmatch(r"[\s:|-]+", line):
                headers = []
            continue
        cells = [c.strip().lower() for c in line.strip().strip("|").split("|")]
        if cells[0] in {"version", "release", "product", "product version"}:
            headers = cells
            continue
        if len(headers) != len(cells) or not cells[0]:
            continue
        name = cells[0]
        if re.fullmatch(r"\d+(?:\.\d+)*", name):
            # An unlabeled version number is meaningful only on the matching product host.
            host_labels = (urlsplit(url).hostname or "").split(".")[:-1]
            name = next((f"{host} {name}" for host in host_labels if f"{host} {name}" in words), "")
        if not name or not re.search(rf"(?<!\w){re.escape(name)}(?!\w|\.\d)", words):
            continue
        row = dict(zip(headers, cells))
        start = next((_day(row[k]) for k in ("first release", "initial release", "release date", "released") if k in row), None)
        if not start:
            continue
        if "support" in words:
            end = next((_day(row[k]) for k in ("end of life", "end of support", "end of life (final release)") if k in row), None)
            if end is None or end < start or as_of == end:
                continue
            verb = "supported" if start <= as_of < end else "did not support"
            premise = f"The project {verb} {name} on {dates[0]}."
        elif re.search(r"\b(?:release|released|launched|launch|debut|debuted)\b", words):
            premise = f"{name} was first released on {start.strftime('%B')} {start.day}, {start.year}."
        else:
            continue
        return premise, line.strip()
    return None


@lru_cache(maxsize=1)
def _load():
    if not (MODEL_DIR / "model_quantized.onnx").is_file():
        return None
    import onnxruntime as ort
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(str(MODEL_DIR / "model_quantized.onnx"), options,
                                   providers=["CPUExecutionProvider"])
    tokenizer = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    return tokenizer, session


_LEGAL_ENTITY_SUFFIX_RE = re.compile(r"(?i)(?:,?\s+\b(?:corp\.?|corporation|inc\.?|incorporated|ltd\.?|limited|llc|plc))\b\.?$")
_NON_DISTINCTIVE_ENTITY_TOKENS = {
    "the", "this", "that", "these", "those", "when", "after", "before", "and", "for", "with",
    "series", "release", "version", "updates", "update", "program", "tier", "plan", "company", "organization",
}
_CONTENT_STOPWORDS = {
    "about", "after", "against", "already", "also", "been", "being", "between", "both", "could",
    "currently", "does", "during", "each", "even", "every", "from", "have", "having", "into",
    "looks", "more", "most", "much", "only", "other", "over", "same", "serves", "should", "since",
    "some", "such", "than", "that", "their", "them", "then", "there", "these", "they", "think",
    "this", "those", "through", "under", "until", "very", "what", "when", "where", "which", "while",
    "with", "without", "would",
}


def _collect_distinctive_entities(claim) -> list[str]:
    raw = claim.get("entities", []) if isinstance(claim, dict) else (getattr(claim, "entities", None) or [])
    ent_primary = claim.get("entity") if isinstance(claim, dict) else getattr(claim, "entity", None)
    text = str(claim.get("text") if isinstance(claim, dict) else getattr(claim, "text", "") or "")
    candidates = [str(e).strip() for e in (raw or []) if str(e).strip()]
    if ent_primary and str(ent_primary).strip() not in candidates:
        candidates.insert(0, str(ent_primary).strip())

    # Deduplicate substrings like ["Python", "Python 3.15"] for "latest" queries
    is_latest_version_claim = bool(
        re.search(r"\b(?:latest|newest|current\s+(?:stable|major)?\s*(?:release|version))\b", text, re.IGNORECASE)
    )
    cleaned: list[str] = []
    for cand in candidates:
        base_ver = re.match(r"^(.*?)\s+v?\d+(?:\.\d+)*$", cand, re.IGNORECASE)
        if base_ver and is_latest_version_claim and base_ver.group(1).strip():
            cand = base_ver.group(1).strip()
        if not any(cand.casefold() == existing.casefold() for existing in cleaned):
            cleaned.append(cand)
    # Drop redundant bare base entity if a specific multi-token variant is present (unless latest-version)
    deduped = []
    for ent in cleaned:
        low = ent.casefold()
        if any(other.casefold() != low and other.casefold().startswith(low + " ") for other in cleaned):
            continue
        deduped.append(ent)
    return deduped


def _entity_present_in_haystack(ent: str, haystack: str, *, allow_twitter_alias: bool = False) -> bool:
    core = _LEGAL_ENTITY_SUFFIX_RE.sub("", ent).strip() or ent.strip()
    core_low = core.casefold()

    # Major-minor version fallback (e.g. "Python 2.7" matches "Python 2" for series-wide sunset notices)
    m_ver = re.match(r"^(?P<prod>[A-Za-z][\w\s.-]*?)\s+v?(?P<maj>\d+)\.(?P<rest>\d+(?:\.\d+)*)$", core, re.IGNORECASE)
    if m_ver:
        prod_toks = [t for t in re.findall(r"[^\W_]+", m_ver.group("prod").casefold()) if t and t not in _NON_DISTINCTIVE_ENTITY_TOKENS]
        if prod_toks and all(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", haystack) for t in prod_toks):
            maj = m_ver.group("maj")
            full_v = f"{maj}.{m_ver.group('rest')}"
            if re.search(rf"(?<!\w){re.escape(full_v)}(?!\w)", haystack):
                return True
            if re.search(rf"(?<!\w){re.escape(prod_toks[-1])}\s+{re.escape(maj)}(?!\w|\.\d)", haystack):
                return True
        return False

    # Single CamelCase brand identifier (e.g. NebulaCloud != NebulaBlock, OpenAI)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9]+", core):
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", core).casefold()
        if re.search(rf"(?<!\w){re.escape(core_low)}(?!\w)", haystack):
            return True
        if spaced != core_low and re.search(rf"(?<!\w){re.escape(spaced)}(?!\w)", haystack):
            return True
        return bool(allow_twitter_alias and core_low == "x" and re.search(r"(?<!\w)twitter(?!\w)", haystack))

    toks = [
        t for t in re.findall(r"[^\W_]+", core_low)
        if t and t not in _NON_DISTINCTIVE_ENTITY_TOKENS
    ]
    if not toks:
        return True
    for tok in toks:
        if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", haystack):
            continue
        if allow_twitter_alias and tok == "x" and re.search(r"(?<!\w)twitter(?!\w)", haystack):
            continue
        return False
    return True


def source_matches_claim_entities(claim, body: str, *, url: str = "", title: str = "") -> bool:
    """Return True iff every distinctive claim entity/subject is genuinely grounded in the source."""
    text = str(claim.get("text") if isinstance(claim, dict) else getattr(claim, "text", "") or "")
    haystack = f"{title} {body} {url}".replace("_", " ").replace("\u2019", "'").casefold()
    entities = _collect_distinctive_entities(claim)
    if not entities:
        # Infer proper nouns from mid-sentence capitalized tokens if extractor provided none
        inferred = [
            word for word in re.findall(r"\b[A-Z][A-Za-z0-9]{2,}\b", text)
            if word.lower() not in _NUMBER_WORDS | {"the", "this", "that", "these", "those", "when", "after", "before", "suppose", "imagine"}
            and not _day(f"{word} 1, 2000")
        ]
        entities = inferred
    if entities:
        allow_alias = len(entities) > 1
        return all(_entity_present_in_haystack(ent, haystack, allow_twitter_alias=allow_alias) for ent in entities)

    # Generic claims with zero proper nouns: require concrete lexical overlap rather than blind NLI
    content_toks = [
        tok for tok in re.findall(r"[a-z0-9]{4,}", text.casefold())
        if tok not in _CONTENT_STOPWORDS
    ]
    if not content_toks:
        return False
    matched = sum(1 for tok in set(content_toks) if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", haystack))
    return matched >= min(2, len(set(content_toks)))


def evaluate_passages(claim, results, *, include_context=False):
    """Return only evidence-specific assessments. Every directional label carries its source quote."""
    with _load_lock:
        model = _load()
    if model is None:
        return {}
    import numpy as np

    tokenizer, session = model
    text = claim.text
    claim_type = str(getattr(claim, "type", "other") or "other").lower()
    is_role_claim = claim_type == "leadership" or bool(
        re.search(r"\b(?:CEO|chief executive officer|president)\b", text, re.IGNORECASE)
    )
    claim_negated = bool(re.search(r"\b(?:not|no longer|never|former)\b", text, re.IGNORECASE))
    numbers = set(re.findall(r"\b\d+(?:\.\d+)*\b", text))
    named_versions = [
        (name, version) for name, version in re.findall(r"\b([A-Z][\w.-]*) (\d+(?:\.\d+)*)\b", text)
        if not _day(f"{name} 1, 2000")
    ]
    output = {}
    for item in results:
        url = item["url"]
        title = str(item.get("title") or "")
        body = str(item.get("raw_content") or item.get("content") or item.get("snippet") or "")
        table = _lifecycle_passage(text, body[:12000], url)
        quote = find_relevant_passage(body[:12000], text, claim.numerical_value, max_len=800)
        if include_context and quote:
            # Dates, subjects and pronouns can be established by neighboring sentences.
            # Keep a contiguous span so its provenance can still be checked byte for byte.
            start = body.find(quote)
            if start >= 0:
                quote = body[max(0, start - 400):min(12000, start + len(quote) + 400)].strip()
        premise = quote
        if table:
            premise, quote = table
        stance = "contextual"
        entity_ok = bool(table) or source_matches_claim_entities(claim, premise or body, url=url, title=title)
        if premise and entity_ok:
            pair = tokenizer.encode(premise, text)
            scores = session.run(None, {
                "input_ids": np.array([pair.ids], dtype=np.int64),
                "attention_mask": np.array([pair.attention_mask], dtype=np.int64),
            })[0][0]
            probs = np.exp(scores - scores.max())
            probs /= probs.sum()
            source_numbers = set(re.findall(r"\b\d+(?:\.\d+)*\b", premise))
            other_version = False
            for name, version in named_versions:
                mentioned = re.findall(rf"\b{re.escape(name)}\s+(\d+(?:\.\d+)*)", quote, re.I)
                if mentioned and all(re.sub(r"(?:\.0)+$", "", v) != re.sub(r"(?:\.0)+$", "", version)
                                     for v in mentioned):
                    other_version = True
            prerelease_only = (
                re.search(r"\b(first|final|initial) release\b", text, re.I)
                and re.search(r"\b(release candidate|start of .*?development|initial commit|alpha|beta)\b", quote, re.I)
                and not re.search(r"\b(?:final|stable) (?:release|version)\b", quote, re.I)
            )
            # Protect "X.Y is the latest stable release" against NLI false-negative on "X.Y.0 is the newest major release"
            positive_latest_version = (
                claim_type == "version"
                and not claim_negated
                and bool(re.search(r"\b(?:latest|newest|current)\s+(?:stable\s+)?(?:major\s+)?(?:release|version)\b", text, re.I))
                and bool(re.search(r"\b(?:latest|newest|current)\s+(?:stable\s+)?(?:major\s+)?(?:release|version)\b", quote, re.I))
                and not other_version
                and bool(numbers.intersection({re.sub(r"(?:\.0)+$", "", n) for n in source_numbers} | source_numbers))
            )
            # Protect universal "ended all updates" against false support from "ended free updates" when ESU/paid updates exist
            partial_free_only = (
                bool(re.search(r"\bended\s+all\b", text, re.I))
                and bool(re.search(r"\bfree\s+(?:security\s+)?updates\b", quote, re.I))
                and not re.search(r"\bpaid\b", quote, re.I)
            )
            # Guard present-tense role claims against cherry-picked relative clauses in resignation articles
            departure_ctx = f"{url} {title} {quote}"
            has_role_departure = (
                is_role_claim
                and not claim_negated
                and bool(re.search(
                    r"\b(?:resign(?:ed|s|ing|ation)?|step(?:ped|s|ping)[-\s]+down|depart(?:ed|ing|s)|ousted|dismissed|former[-\s]+(?:ceo|chief)|ex-[a-z0-9]+[-\s]+ceo)\b",
                    departure_ctx,
                    re.I,
                ))
                and not re.search(r"\b(?:reinstated|returns?\s+as|returned\s+as|back\s+as|brings\s+.+?\s+back)\b", departure_ctx, re.I)
            )
            if (positive_latest_version or (probs[1] >= 0.90 and numbers.issubset(source_numbers))) and not has_role_departure and not partial_free_only:
                stance = "supports"
            elif probs[0] >= 0.95 and not other_version and not prerelease_only and not positive_latest_version and (not numbers or source_numbers):
                stance = "contradicts"
        output[url] = {"url": url, "stance": stance, "quotation": quote if stance != "contextual" else None}
    if output and not include_context and all(row["stance"] == "contextual" for row in output.values()):
        return evaluate_passages(claim, results, include_context=True)
    return output
