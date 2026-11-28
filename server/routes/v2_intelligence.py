"""FreshGate 2.0 API endpoints: Temporal Truth Graph, Decision Traces, Certificates, Dependencies, Replay 2.0."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import hmac
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from core.atomic_claims import decompose_compound_clause, enrich_atomic_claim
from core.certificates import verify_certificate_integrity
from core.dependency_graph import build_claim_dependency_graph
from core.persistence import get_feature_store
from core.replay import replay_historical_v2, replay_live_reverify_v2
from core.store_v2 import get_v2_store
from core.temporal_graph import TemporalTruthGraph
from server.users import optional_current_user

router = APIRouter(prefix="/api/v2", tags=["freshgate-v2"])


def require_user_or_admin_v2(request: Request) -> Dict[str, Any]:
    import os
    user = optional_current_user(request)
    if user:
        return {"type": "user", "user": user}
    admin_key = os.getenv("FRESHGATE_ADMIN_KEY", "").strip()
    hdr_key = (request.headers.get("X-Admin-Key") or "").strip()
    if admin_key and hdr_key and hmac.compare_digest(hdr_key, admin_key):
        return {"type": "admin", "user": None}
    raise HTTPException(status_code=401, detail="Authentication required")


class CertificateVerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certificate: Dict[str, Any]
    answer_text: Optional[str] = None


class DependencyAnalyzeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: Optional[str] = None
    claims: Optional[List[Dict[str, Any]]] = None


def _auth_scope(auth: Dict[str, Any]) -> tuple[Optional[str], bool]:
    if auth.get("type") == "admin":
        return None, True
    user = auth.get("user")
    if isinstance(user, dict):
        return str(user.get("_id") or user.get("id")), False
    return None, False


@router.get("/intelligence")
async def intelligence_summary(auth: Dict[str, Any] = Depends(require_user_or_admin_v2)):
    v2 = get_v2_store()
    owner_id, allow_all = _auth_scope(auth)
    metrics = v2.get_intelligence_metrics(owner_id=owner_id if not allow_all else None)
    events = v2.list_recent_temporal_events(limit=25)
    return {**metrics, "recent_temporal_events": events}


@router.get("/temporal-graph/{entity}")
async def temporal_graph_lookup(
    entity: str,
    attribute: Optional[str] = None,
    claimed_value: Optional[str] = None,
    generated_at: Optional[str] = None,
    _auth: Dict[str, Any] = Depends(require_user_or_admin_v2),
):
    ttg = TemporalTruthGraph(store=get_v2_store())
    return ttg.inspect_entity_attribute(
        entity,
        attribute,
        claimed_value=claimed_value,
        generated_at=generated_at,
    )


@router.get("/certificates/{verification_id}")
async def get_verification_certificate(verification_id: str, auth: Dict[str, Any] = Depends(require_user_or_admin_v2)):
    owner_id, allow_all = _auth_scope(auth)
    cert = get_v2_store().get_certificate(verification_id, owner_id=owner_id, allow_all=allow_all)
    if not cert:
        raise HTTPException(status_code=404, detail="Verification certificate not found")
    return cert


@router.post("/certificates/verify")
async def verify_certificate(body: CertificateVerifyBody):
    return verify_certificate_integrity(body.certificate, answer_text=body.answer_text)


@router.get("/revisions")
async def list_source_revisions(canonical_url: str, limit: int = 20, _auth: Dict[str, Any] = Depends(require_user_or_admin_v2)):
    revs = get_v2_store().get_source_revisions(canonical_url, limit=min(100, max(1, limit)))
    return {"canonical_url": canonical_url, "total": len(revs), "revisions": revs}


@router.post("/dependencies")
async def analyze_dependencies(body: DependencyAnalyzeBody):
    items: List[Dict[str, Any]] = []
    if body.claims:
        for idx, raw in enumerate(body.claims):
            enr = enrich_atomic_claim({**raw, "id": raw.get("id") or f"c{idx + 1}"})
            items.append(enr.model_dump())
    elif body.answer:
        clauses = decompose_compound_clause(body.answer)
        for idx, clause in enumerate(clauses, 1):
            items.append(enrich_atomic_claim({"id": f"c{idx}", "text": clause}).model_dump())
    else:
        raise HTTPException(status_code=422, detail="Provide either answer or claims")
    return {"claims": items, "dependency_graph": build_claim_dependency_graph(items)}


@router.get("/replay/{identifier}/historical")
async def replay_historical_endpoint(identifier: str, auth: Dict[str, Any] = Depends(require_user_or_admin_v2)):
    owner_id, allow_all = _auth_scope(auth)
    is_ver_id = identifier.startswith("ver-")
    return replay_historical_v2(
        verification_id=identifier if is_ver_id else None,
        claim_fingerprint=None if is_ver_id else identifier,
        store=get_feature_store(),
        v2_store=get_v2_store(),
        owner_id=owner_id,
        allow_all=allow_all,
    )


@router.post("/replay/{identifier}/live")
async def replay_live_endpoint(identifier: str, req: Request, auth: Dict[str, Any] = Depends(require_user_or_admin_v2)):
    from server.app import build_request_pipeline
    owner_id, allow_all = _auth_scope(auth)
    is_ver_id = identifier.startswith("ver-")
    pipeline = build_request_pipeline()
    try:
        return await replay_live_reverify_v2(
            verification_id=identifier if is_ver_id else None,
            claim_fingerprint=None if is_ver_id else identifier,
            pipeline=pipeline,
            store=get_feature_store(),
            v2_store=get_v2_store(),
            owner_id=owner_id,
            allow_all=allow_all,
        )
    finally:
        if hasattr(pipeline.verifier, "tavily_client") and hasattr(pipeline.verifier.tavily_client, "aclose"):
            await pipeline.verifier.tavily_client.aclose()
