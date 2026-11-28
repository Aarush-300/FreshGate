"""Claim Dependency Graph engine for FreshGate 2.0.

Builds a cycle-free directed graph across atomic claims within an answer and across monitored claims
in storage, detecting conclusion-premise, ownership, derived-pricing, and availability dependencies
so upstream factual changes trigger targeted downstream review flags rather than naive global invalidation.
"""

from __future__ import annotations

import hashlib
import re
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from core.schemas_v2 import ClaimDependencyEdge

CONCLUSION_CUE_RE = re.compile(
    r"(?i)^\s*(?:therefore|consequently|thus|hence|as a result|which means|meaning that|so\b|accordingly)[,\s]+"
)
OWNERSHIP_CUE_RE = re.compile(r"(?i)\b(?:owns|acquired|operates|subsidiary of|belongs to|acquired by|offers)\b")


def _norm_tokens(text: str) -> Set[str]:
    stop = {
        "the", "a", "an", "is", "are", "was", "were", "in", "on", "at", "of", "for", "to", "and",
        "or", "with", "that", "this", "by", "from", "as", "it", "per", "currently", "now", "today",
    }
    return {t for t in re.findall(r"[a-z0-9\.\$₹€£]+", (text or "").lower()) if len(t) >= 2 and t not in stop}


def _entities_overlap(c1: Dict[str, Any], c2: Dict[str, Any]) -> Set[str]:
    e1 = {str(e).strip().lower() for e in (c1.get("entities") or []) if str(e).strip()}
    e2 = {str(e).strip().lower() for e in (c2.get("entities") or []) if str(e).strip()}
    if c1.get("entity"):
        e1.add(str(c1["entity"]).strip().lower())
    if c2.get("entity"):
        e2.add(str(c2["entity"]).strip().lower())
    return e1 & e2


def _has_path(adjacency: Dict[str, List[str]], start: str, target: str) -> bool:
    if start == target:
        return True
    visited: Set[str] = set()
    queue = deque([start])
    while queue:
        node = queue.popleft()
        if node == target:
            return True
        if node in visited:
            continue
        visited.add(node)
        for nxt in adjacency.get(node, []):
            if nxt not in visited:
                queue.append(nxt)
    return False


def build_claim_dependency_graph(claims: Iterable[Any]) -> Dict[str, Any]:
    """Infer directed acyclic dependencies among claims using structural cues, entity overlap, and shared conclusions."""
    items: List[Dict[str, Any]] = []
    for idx, c in enumerate(claims):
        if hasattr(c, "model_dump"):
            d = c.model_dump()
        elif isinstance(c, dict):
            d = dict(c)
        else:
            d = {"id": f"c{idx + 1}", "text": str(c)}
        d.setdefault("id", f"c{idx + 1}")
        d.setdefault("claim_fingerprint", d["id"])
        items.append(d)

    edges: List[ClaimDependencyEdge] = []
    adjacency: Dict[str, List[str]] = {it["id"]: [] for it in items}
    seen_pairs: Set[Tuple[str, str]] = set()

    def try_add_edge(src: Dict[str, Any], dst: Dict[str, Any], dep_type: str, rationale: str, confidence: float) -> None:
        sid, tid = str(src["id"]), str(dst["id"])
        if sid == tid or (sid, tid) in seen_pairs:
            return
        # Enforce DAG property: reject edge if dst can already reach src
        if _has_path(adjacency, tid, sid):
            return
        seen_pairs.add((sid, tid))
        adjacency.setdefault(sid, []).append(tid)
        edge_id = "dep-" + hashlib.sha256(f"{sid}->{tid}:{dep_type}".encode("utf-8")).hexdigest()[:16]
        edges.append(
            ClaimDependencyEdge(
                edge_id=edge_id,
                source_claim_id=sid,
                target_claim_id=tid,
                dependency_type=dep_type,
                rationale=rationale,
                confidence=confidence,
            )
        )

    for i, target in enumerate(items):
        target_text = str(target.get("text") or "")
        target_tokens = _norm_tokens(target_text)
        has_conclusion_cue = bool(CONCLUSION_CUE_RE.search(target_text))

        # Compare earlier claims (and bidirectional structural ownership claims)
        for j, source in enumerate(items):
            if i == j:
                continue
            source_text = str(source.get("text") or "")
            source_tokens = _norm_tokens(source_text)
            shared_entities = _entities_overlap(source, target)
            shared_tokens = source_tokens & target_tokens

            # Explicit premise -> conclusion cue
            if j < i and has_conclusion_cue and (shared_entities or len(shared_tokens) >= 2):
                dep_type = "premise"
                if any(tok.startswith(("$", "₹", "€", "£")) or tok.isdigit() for tok in shared_tokens):
                    dep_type = "derived_pricing"
                try_add_edge(
                    source,
                    target,
                    dep_type,
                    f"Explicit conclusion claim references premise tokens ({', '.join(sorted(shared_tokens)[:4])})",
                    0.85,
                )
                continue

            # Ownership/parent entity relationship bridging derived entity statements
            if j < i and OWNERSHIP_CUE_RE.search(source_text) and shared_entities:
                source_attr = str(source.get("attribute") or "").lower()
                target_attr = str(target.get("attribute") or "").lower()
                if source_attr in {"ownership", "acquisition", "operator"} or target_attr != source_attr:
                    # Target mentions the subsidiary/product OR mentions the owner with an attribute of the owned entity
                    if len(shared_tokens) >= 1:
                        try_add_edge(
                            source,
                            target,
                            "ownership",
                            f"Shares entity ({', '.join(sorted(shared_entities))}) anchored by ownership claim",
                            0.78,
                        )
                        continue

            # Availability or composite pricing synthesis
            if j < i and shared_entities and len(shared_tokens) >= 3:
                if (target.get("location") and target.get("location") == source.get("location")) or (
                    target.get("claimed_value") and source.get("claimed_value") and target.get("claimed_value") == source.get("claimed_value")
                ):
                    try_add_edge(
                        source,
                        target,
                        "derived_composite",
                        f"Shares entity and scoped attribute ({', '.join(sorted(shared_tokens)[:3])})",
                        0.72,
                    )

    reverse_deps: Dict[str, List[str]] = {it["id"]: [] for it in items}
    for edge in edges:
        reverse_deps.setdefault(edge.target_claim_id, []).append(edge.source_claim_id)

    return {
        "nodes": [
            {
                "claim_id": it["id"],
                "claim_fingerprint": it.get("claim_fingerprint"),
                "entity": it.get("entity"),
                "attribute": it.get("attribute"),
                "dependencies": reverse_deps.get(it["id"], []),
                "dependents": adjacency.get(it["id"], []),
            }
            for it in items
        ],
        "edges": [e.model_dump() for e in edges],
        "adjacency": adjacency,
        "reverse_dependencies": reverse_deps,
    }


def propagate_dependency_review(
    graph: Dict[str, Any],
    changed_claim_ids: Iterable[str],
) -> Dict[str, List[str]]:
    """Compute transitive downstream claims requiring re-verification without marking them falsely contradicted."""
    adjacency: Dict[str, List[str]] = graph.get("adjacency") or {}
    roots = [str(cid) for cid in changed_claim_ids]
    impacted: Dict[str, List[str]] = {}
    for root in roots:
        queue = deque(adjacency.get(root, []))
        visited: Set[str] = set()
        while queue:
            dep = queue.popleft()
            if dep in visited or dep == root:
                continue
            visited.add(dep)
            impacted.setdefault(dep, []).append(root)
            for nxt in adjacency.get(dep, []):
                if nxt not in visited:
                    queue.append(nxt)
    return impacted
