"""Policy storage adapters and deterministic policy evaluation."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from core.models import Claim, Source
from core.persistence import SQLiteFeatureStore, get_feature_store
from core.policy_models import PolicyConfig, PolicyPreviewClaim
from core.sources import extract_clean_domain


def policy_from_record(record: dict[str, Any]) -> PolicyConfig:
    values = dict(record.get("configuration") or {})
    values.update({
        "id": record["id"],
        "name": record["name"],
        "description": record["description"],
        "enabled": record["enabled"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    })
    return PolicyConfig.model_validate(values)


def get_policy(policy_id: str, store: Any = None) -> Optional[PolicyConfig]:
    record = (store or get_feature_store()).get_policy(policy_id)
    return policy_from_record(record) if record else None


def list_policies(store: Any = None, limit: int = 100, offset: int = 0) -> list[PolicyConfig]:
    return [policy_from_record(row) for row in (store or get_feature_store()).list_policies(limit, offset)]


def create_policy(values: dict[str, Any], store: Any = None) -> PolicyConfig:
    policy = PolicyConfig.model_validate(values)
    repository = store or get_feature_store()
    record = repository.create_policy({
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "enabled": policy.enabled,
        "configuration": policy.settings(),
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
    })
    return policy_from_record(record)


def update_policy(policy_id: str, values: dict[str, Any], store: Any = None) -> Optional[PolicyConfig]:
    repository = store or get_feature_store()
    current_record = repository.get_policy(policy_id)
    if current_record is None:
        return None
    current = policy_from_record(current_record)
    changes = {key: value for key, value in values.items() if value is not None}
    merged = current.model_dump()
    merged.update(changes)
    merged["id"] = policy_id
    merged["created_at"] = current.created_at
    merged["updated_at"] = datetime.now(timezone.utc).timestamp()
    policy = PolicyConfig.model_validate(merged)
    record = repository.update_policy(policy_id, {
        "name": policy.name,
        "description": policy.description,
        "enabled": policy.enabled,
        "configuration": policy.settings(),
        "updated_at": policy.updated_at,
    })
    return policy_from_record(record) if record else None


def domain_matches(domain: str, patterns: list[str]) -> bool:
    return any(domain == pattern or domain.endswith(f".{pattern}") for pattern in patterns)


def source_is_eligible(source: Source, policy: PolicyConfig, category: str) -> bool:
    domain = extract_clean_domain(source.url) or source.domain.lower().removeprefix("www.")
    if policy.allowed_domains and not domain_matches(domain, policy.allowed_domains):
        return False
    if domain_matches(domain, policy.blocked_domains):
        return False
    if source.authority_score < policy.minimum_source_authority:
        return False

    max_age = policy.category_maximum_evidence_age_days.get(category, policy.maximum_evidence_age_days)
    if max_age is not None:
        if not source.published:
            return False
        try:
            published = datetime.fromisoformat(source.published.replace("Z", "+00:00"))
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return False
        age_seconds = (datetime.now(timezone.utc) - published.astimezone(timezone.utc)).total_seconds()
        if age_seconds < -86400 or age_seconds > max_age * 86400:
            return False
    return True


def cached_result_is_eligible(claim: Claim, policy: PolicyConfig) -> bool:
    sources = claim.sources or []
    eligible = [source for source in sources if source_is_eligible(source, policy, claim.type)]
    if len(eligible) != len(sources):
        return False
    return len(eligible) >= policy.minimum_source_count


def evaluate_policy_preview(policy: PolicyConfig, claims: list[PolicyPreviewClaim]) -> dict[str, Any]:
    evaluations = []
    failed = False
    for claim in claims:
        included = claim.category in policy.categories
        eligible_sources = []
        for raw_source in claim.sources:
            try:
                source = Source.model_validate(raw_source)
            except Exception:
                continue
            if source_is_eligible(source, policy, claim.category):
                eligible_sources.append(source)
        meets_sources = len(eligible_sources) >= policy.minimum_source_count if included else True
        score_threshold = policy.category_minimum_freshness_scores.get(
            claim.category, policy.minimum_freshness_score
        )
        meets_score = (
            claim.freshness_score is not None and claim.freshness_score >= score_threshold
        ) if included else True
        claim_passes = included and meets_sources and meets_score
        if included and not claim_passes:
            failed = True
        evaluations.append({
            "claim_id": claim.id,
            "category": claim.category,
            "included": included,
            "eligible_source_count": len(eligible_sources),
            "required_source_count": policy.minimum_source_count if included else 0,
            "meets_source_requirements": meets_sources,
            "freshness_score": claim.freshness_score,
            "minimum_freshness_score": score_threshold if included else None,
            "meets_freshness_threshold": meets_score,
            "decision": "pass" if claim_passes else ("not_applicable" if not included else "policy_failed"),
        })

    if failed:
        overall = {"shadow": "would_fail", "warn": "warning", "enforce": "rejected"}[policy.verification_mode]
    else:
        overall = "accepted"
    return {
        "policy_id": policy.id,
        "policy_name": policy.name,
        "verification_mode": policy.verification_mode,
        "decision": overall,
        "accepted": not (failed and policy.verification_mode == "enforce"),
        "claims": evaluations,
    }


def evaluate_policy_result(policy: PolicyConfig, claims: list[Claim]) -> dict[str, Any]:
    """Evaluate Policy Studio 1.0 + 2.0 conditions without overriding factual truth into SUPPORTED."""
    preview_claims = [
        PolicyPreviewClaim(
            id=claim.id,
            text=claim.text,
            category=claim.type,
            sources=[source.model_dump() for source in claim.sources],
            freshness_score=claim.score,
        )
        for claim in claims
    ]
    base = evaluate_policy_preview(policy, preview_claims)

    # Policy Studio 2.0 extended checks over rich FreshGate 2.0 Claim objects
    extra_failures: list[dict[str, Any]] = []
    min_qual = float(getattr(policy, "min_evidence_quality", 0.0) or 0.0)
    req_auth = bool(getattr(policy, "require_authoritative_sources", False))
    req_indep = int(getattr(policy, "require_independent_corroboration", 1) or 1)
    req_quote = bool(getattr(policy, "require_quotation_validation", False))
    allowed_verdicts = {v.upper() for v in (getattr(policy, "allowed_verdicts", None) or []) if v}
    conflict_mode = str(getattr(policy, "conflicting_evidence_handling", "flag") or "flag")
    unverifiable_mode = str(getattr(policy, "unverifiable_claim_handling", "allow") or "allow")
    human_stale = bool(getattr(policy, "require_human_review_for_stale", False))

    human_review_required = False
    for idx, claim in enumerate(claims):
        if claim.type not in policy.categories:
            continue
        reasons: list[str] = []
        canon = str(getattr(claim, "canonical_verdict", None) or (
            "SUPPORTED" if claim.verdict == "confirmed" else (
                "CONFLICTING" if claim.verdict == "partially_supported" else (
                    "UNVERIFIABLE" if claim.verdict == "unverifiable" else "CONTRADICTED"
                )
            )
        )).upper()
        evs = getattr(claim, "evidence_items", None) or []
        eq = getattr(claim, "evidence_quality", None)

        if min_qual > 0.0 and (eq is None or float(eq) < min_qual):
            reasons.append(f"evidence_quality {eq} < required {min_qual}")
        if req_auth and not any((s.is_primary or s.authority_score >= 0.85) for s in (claim.sources or [])):
            reasons.append("missing_authoritative_primary_source")
        if req_indep > 1 and evs:
            from core.source_authority import count_independent_sources
            indep = count_independent_sources(evs)
            if indep < req_indep:
                reasons.append(f"independent_corroboration {indep} < required {req_indep}")
        if req_quote and evs:
            has_valid_q = any(ev.get("quote_validation_status") in {"exact_match", "normalized_match", "matched_in_snippet_only"} for ev in evs)
            if not has_valid_q:
                reasons.append("missing_validated_quotation")
        if allowed_verdicts and canon not in allowed_verdicts and str(claim.verdict).upper() not in allowed_verdicts:
            reasons.append(f"verdict_{canon}_not_in_allowed_verdicts")
        if canon == "CONFLICTING" and conflict_mode in {"reject", "human_review"}:
            if conflict_mode == "human_review":
                human_review_required = True
            else:
                reasons.append("conflicting_evidence_rejected_by_policy")
        if canon == "UNVERIFIABLE" and unverifiable_mode in {"reject", "human_review"}:
            if unverifiable_mode == "human_review":
                human_review_required = True
            else:
                reasons.append("unverifiable_claim_rejected_by_policy")
        if human_stale and canon in {"STALE", "INCORRECT_AT_ORIGIN", "CONTRADICTED"}:
            human_review_required = True

        if reasons:
            extra_failures.append({"claim_id": claim.id, "reasons": reasons})
            if idx < len(base["claims"]):
                base["claims"][idx]["decision"] = "policy_failed"
                base["claims"][idx]["policy_v2_reasons"] = reasons

    if extra_failures:
        base["decision"] = {"shadow": "would_fail", "warn": "warning", "enforce": "rejected"}[policy.verification_mode]
        base["accepted"] = not (policy.verification_mode == "enforce")
    base["v2_violations"] = extra_failures
    base["human_review_required"] = human_review_required
    base["allow_auto_repair"] = bool(getattr(policy, "allow_auto_repair", False))
    base["repair_mode"] = str(getattr(policy, "repair_mode", "suggest_corrections") or "suggest_corrections")
    return base
