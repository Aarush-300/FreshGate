"""Evidence-Backed Answer Certificates with SHA-256 content integrity hashing and optional HMAC signing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from typing import Any, Dict, List, Optional

from core.schemas_v2 import AnswerCertificate, ENGINE_VERSION, RULE_VERSION, canonical_json_hash, utc_now_iso


def _canonical_certificate_body(payload: Dict[str, Any]) -> bytes:
    clean = {k: v for k, v in payload.items() if k not in {"certificate_content_hash", "hmac_signature", "signature_algorithm"}}
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")


def generate_answer_certificate_dict(
    *,
    verification_id: str,
    answer_text: str,
    claims: List[Any],
    policy_evaluation: Optional[Dict[str, Any]] = None,
    correction_status: str = "none",
    signing_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Create an exportable SHA-256 integrity receipt dict without redundant Pydantic round-trip."""
    answer_hash = hashlib.sha256((answer_text or "").encode("utf-8")).hexdigest()
    claim_verdicts: List[Dict[str, Any]] = []
    evidence_refs: List[Dict[str, Any]] = []
    revision_hashes: List[str] = []
    claim_scores: Dict[str, Any] = {}

    for idx, c in enumerate(claims):
        if isinstance(c, dict):
            cd = c
            cid = str(cd.get("id") or f"c{idx + 1}")
            ev_list = cd.get("evidence_items") or []
        else:
            cd = {
                "claim_fingerprint": getattr(c, "claim_fingerprint", None),
                "canonical_verdict": getattr(c, "canonical_verdict", None),
                "verdict": getattr(c, "verdict", None),
                "reason_code": getattr(c, "reason_code", None),
                "volatility_class": getattr(c, "volatility_class", None),
                "score": getattr(c, "score", None),
                "evidence_quality": getattr(c, "evidence_quality", None),
                "confidence": getattr(c, "confidence", None),
            }
            cid = str(getattr(c, "id", None) or f"c{idx + 1}")
            ev_list = getattr(c, "evidence_items", None) or []
        claim_verdicts.append({
            "claim_id": cid,
            "claim_fingerprint": cd.get("claim_fingerprint"),
            "canonical_verdict": cd.get("canonical_verdict"),
            "verdict": cd.get("verdict"),
            "reason_code": cd.get("reason_code"),
            "volatility_class": cd.get("volatility_class"),
        })
        claim_scores[cid] = {
            "freshness_score": cd.get("score"),
            "evidence_quality": cd.get("evidence_quality"),
            "verification_confidence": cd.get("confidence"),
        }
        for ev in ev_list:
            evidence_refs.append({
                "claim_id": cid,
                "evidence_id": ev.get("evidence_id"),
                "canonical_url": ev.get("canonical_url") or ev.get("original_url"),
                "source_revision_id": ev.get("source_revision_id"),
                "quote_validation_status": ev.get("quote_validation_status"),
            })
            if ev.get("content_hash") and ev["content_hash"] not in revision_hashes:
                revision_hashes.append(ev["content_hash"])

    avg_score = round(sum(s["freshness_score"] for s in claim_scores.values() if isinstance(s.get("freshness_score"), (int, float))) / max(1, len(claim_scores)), 2) if claim_scores else 100
    body_dict = {
        "certificate_id": f"cert-{uuid.uuid4().hex[:16]}",
        "verification_id": verification_id,
        "answer_hash": answer_hash,
        "verification_timestamp": utc_now_iso(),
        "engine_version": ENGINE_VERSION,
        "rule_version": RULE_VERSION,
        "applied_policy": policy_evaluation,
        "claim_verdicts": claim_verdicts,
        "evidence_references": evidence_refs,
        "source_revision_hashes": sorted(revision_hashes),
        "freshness_scores": {"average": avg_score, "per_claim": claim_scores},
        "correction_status": correction_status,
        "integrity_statement": AnswerCertificate.model_fields["integrity_statement"].default,
    }
    raw_bytes = _canonical_certificate_body(body_dict)
    content_hash = hashlib.sha256(raw_bytes).hexdigest()

    key = (signing_key or os.getenv("FRESHGATE_CERTIFICATE_SIGNING_KEY") or "").strip()
    hmac_sig = None
    sig_alg = "sha256-content-hash"
    if key:
        hmac_sig = hmac.new(key.encode("utf-8"), content_hash.encode("utf-8"), hashlib.sha256).hexdigest()
        sig_alg = "hmac-sha256"

    return {
        **body_dict,
        "certificate_content_hash": content_hash,
        "hmac_signature": hmac_sig,
        "signature_algorithm": sig_alg,
    }


def generate_answer_certificate(
    *,
    verification_id: str,
    answer_text: str,
    claims: List[Any],
    policy_evaluation: Optional[Dict[str, Any]] = None,
    correction_status: str = "none",
    signing_key: Optional[str] = None,
) -> AnswerCertificate:
    """Create an exportable SHA-256 integrity receipt for a completed verification run."""
    return AnswerCertificate(
        **generate_answer_certificate_dict(
            verification_id=verification_id,
            answer_text=answer_text,
            claims=claims,
            policy_evaluation=policy_evaluation,
            correction_status=correction_status,
            signing_key=signing_key,
        )
    )


def verify_certificate_integrity(
    certificate: Dict[str, Any],
    *,
    answer_text: Optional[str] = None,
    signing_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify certificate SHA-256 content hash, optional answer hash match, and optional HMAC."""
    expected_hash = certificate.get("certificate_content_hash")
    recomputed = hashlib.sha256(_canonical_certificate_body(certificate)).hexdigest()
    hash_valid = bool(expected_hash) and hmac.compare_digest(str(expected_hash), recomputed)

    answer_match = None
    if answer_text is not None:
        actual_ans_hash = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()
        answer_match = hmac.compare_digest(actual_ans_hash, str(certificate.get("answer_hash") or ""))

    hmac_valid = None
    key = (signing_key or os.getenv("FRESHGATE_CERTIFICATE_SIGNING_KEY") or "").strip()
    if certificate.get("hmac_signature") is not None:
        if key:
            expected_sig = hmac.new(key.encode("utf-8"), recomputed.encode("utf-8"), hashlib.sha256).hexdigest()
            hmac_valid = hmac.compare_digest(str(certificate["hmac_signature"]), expected_sig)
        else:
            hmac_valid = False

    valid = hash_valid and (answer_match is not False) and (hmac_valid is not False)
    return {
        "valid": valid,
        "content_hash_valid": hash_valid,
        "recomputed_hash": recomputed,
        "answer_hash_match": answer_match,
        "hmac_valid": hmac_valid,
        "signature_algorithm": certificate.get("signature_algorithm", "sha256-content-hash"),
        "note": "Verifies stored record integrity and provenance only; does not guarantee infallible factual truth.",
    }
