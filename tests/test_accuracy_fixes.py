"""Targeted regression tests for rate-limit handling, non-factual exclusion, entity grounding, and leadership chronology."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from core.extractor import ClaimExtractor
from core.llm_manager import LLMErrorType, classify_http_error
from core.local_judge import MODEL_DIR, evaluate_passages, source_matches_claim_entities
from core.models import Claim
from core.temporal import analyze_temporal_state
from core.verdict_engine import settle_verdict_deterministic
from core.verifier import ClaimVerifier
from core.verifier_orchestrator import _derive_deterministic_evaluations, _resolve_reinstated_or_historical_conflicts
from core.pipeline import FreshGatePipeline
from core.cache import SQLiteClaimCache
from core.persistence import SQLiteFeatureStore
from core.persistence_v2 import SQLiteV2Store


def test_groq_tpm_rate_limit_with_billing_url_is_transient_and_parses_delay():
    body = json.dumps({
        "error": {
            "message": (
                "Rate limit reached for model `openai/gpt-oss-20b` on tokens per minute (TPM): "
                "Limit 8000, Used 7472, Requested 1662. Please try again in 8.504s. "
                "Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/settings/billing."
            ),
            "type": "tokens",
            "code": "rate_limit_exceeded",
        }
    })
    detail = classify_http_error(429, body, {})
    assert detail.error_type == LLMErrorType.RATE_LIMIT_EXCEEDED
    assert detail.is_transient is True
    assert detail.retry_after_seconds == pytest.approx(8.504, rel=1e-3)


@pytest.mark.asyncio
async def test_extract_document_excludes_opinions_and_hypotheticals_when_omitted_or_fallback():
    source = (
        "Product Alpha costs $25 per month. "
        "I think dark dashboards look much better than light ones for developers. "
        "Suppose quantum browsers replace servers by 2040; imagine how fast web apps will feel."
    )
    client = AsyncMock()
    client.complete.return_value = json.dumps([
        {"id": "c1", "text": "Product Alpha costs $25 per month.", "source_sentence": 1, "type": "pricing"}
    ])
    res_llm = await ClaimExtractor(llm_client=client).extract_document(source)
    assert [c.text for c in res_llm.claims] == ["Product Alpha costs $25 per month."]

    client_fail = AsyncMock()
    client_fail.complete.side_effect = TimeoutError("provider busy")
    res_fb = await ClaimExtractor(llm_client=client_fail).extract_document(source)
    assert [c.text for c in res_fb.claims] == ["Product Alpha costs $25 per month"]


def test_strict_entity_grounding_prevents_similar_company_and_deal_swaps():
    cloud_claim = Claim(
        id="c1",
        text="VertexCloud Enterprise tier costs $47 per seat per month according to internal memos.",
        type="pricing",
        entities=["VertexCloud"],
        claimed_value="$47",
    )
    similar_rows = [
        {
            "url": "https://vertexblock.example/pricing",
            "title": "VertexBlock Pricing",
            "content": "VertexBlock Enterprise sovereign cloud costs $25,000 per month.",
        },
        {
            "url": "https://breachline.example/compare/vertex",
            "title": "Vertex vs Competitor",
            "content": "Vertex Enterprise costs £199 per seat per month.",
        },
        {
            "url": "https://vertexcloud.example/terms",
            "title": "VertexCloud Legal Terms",
            "content": "VertexCloud provides workspace licensing under Enterprise order forms.",
        },
    ]
    assert not source_matches_claim_entities(cloud_claim, similar_rows[0]["content"], url=similar_rows[0]["url"], title=similar_rows[0]["title"])
    assert not source_matches_claim_entities(cloud_claim, similar_rows[1]["content"], url=similar_rows[1]["url"], title=similar_rows[1]["title"])
    assert source_matches_claim_entities(cloud_claim, similar_rows[2]["content"], url=similar_rows[2]["url"], title=similar_rows[2]["title"])

    det_evals, _, _ = _derive_deterministic_evaluations(cloud_claim.model_dump(), similar_rows)
    by_url = {row["url"]: row for row in det_evals}
    assert by_url[similar_rows[0]["url"]]["stance"] == "unrelated"
    assert by_url[similar_rows[1]["url"]]["stance"] == "unrelated"
    assert by_url[similar_rows[2]["url"]]["stance"] == "contextual"

    acq_claim = Claim(
        id="c2",
        text="Globex completed a $9.4 billion acquisition of Nordic Robotics yesterday.",
        type="company_info",
        entities=["Globex", "Nordic Robotics"],
        claimed_value="$9.4 billion",
    )
    other_deal = {
        "url": "https://news.example/globex-figure",
        "title": "Globex acquires Figure Bots",
        "content": "Globex has completed its acquisition of Figure Bots, a robotics company, in a deal valued at $2.9 billion.",
    }
    assert not source_matches_claim_entities(acq_claim, other_deal["content"], url=other_deal["url"], title=other_deal["title"])


def test_leadership_resignation_supersedes_while_reinstatement_resolves_older_ouster():
    # Case 1: Resignation establishes transition -> supersedes -> STALE (contradicted)
    resigned_claim = Claim(
        id="c_res",
        text="Jane Doe currently serves as the CEO of AcmeX Corp.",
        type="leadership",
        entities=["Jane Doe", "AcmeX Corp"],
    )
    resign_rows = [
        {
            "url": "https://news.example/2025-07-09-jane-doe-steps-down",
            "content": "Jane Doe, who has served as CEO of AcmeX since 2023, announced Wednesday she is stepping down as CEO of AcmeX.",
            "published_date": "2025-07-09",
        },
    ]
    det, _, _ = _derive_deterministic_evaluations(resigned_claim.model_dump(), resign_rows)
    assert det[0]["stance"] == "supersedes"

    # Case 2: Older interim transition followed by reinstatement & recent primary support -> SUPPORTED
    reinstated_claim = Claim(
        id="c_rein",
        text="Jordan Roe serves as the Chief Executive Officer of NovaLab.",
        type="leadership",
        entities=["Jordan Roe", "NovaLab"],
    )
    rows = [
        {
            "url": "https://novalab.example/2023-11-17-interim",
            "content": "Chief technology officer appointed interim CEO; Jordan Roe departs the company.",
            "published_date": "2023-11-17",
        },
        {
            "url": "https://novalab.example/2023-11-22-return",
            "content": "NovaLab today announced Jordan Roe returns as CEO and has been reinstated as Chief Executive Officer.",
            "published_date": "2023-11-22",
        },
    ]
    eval_by_url = {
        rows[0]["url"]: {"url": rows[0]["url"], "stance": "contradicts", "quotation": rows[0]["content"]},
        rows[1]["url"]: {"url": rows[1]["url"], "stance": "supports", "quotation": rows[1]["content"]},
    }
    _resolve_reinstated_or_historical_conflicts(reinstated_claim, eval_by_url, rows)
    assert eval_by_url[rows[0]["url"]]["stance"] == "contextual"
    assert eval_by_url[rows[1]["url"]]["stance"] == "supports"


@pytest.mark.asyncio
async def test_post_judge_entity_guard_prevents_llm_entity_swap(workspace_tmp_path):
    class SwapTavily:
        supports_multipass = True

        async def search(self, _q, **_kw):
            return [
                {
                    "url": "https://otherbrand.example/pricing",
                    "title": "OtherBrand Pricing",
                    "content": "OtherBrand Enterprise Sovereign tier costs $25,000 per month with dedicated cluster access.",
                },
                {
                    "url": "https://vertexcloud.example/about",
                    "title": "VertexCloud Terms",
                    "content": "VertexCloud Enterprise software agreements are licensed per organization.",
                },
            ]

    class SwapLLM:
        async def complete(self, prompt: str, system_prompt: str | None = None) -> str:
            if "Analyze and extract" in prompt:
                return json.dumps([
                    {
                        "id": "c1",
                        "text": "VertexCloud Enterprise tier costs $47 per seat per month.",
                        "type": "pricing",
                        "entities": ["VertexCloud"],
                        "numerical_value": "$47",
                    }
                ])
            return json.dumps({
                "verdict": "contradicted",
                "explanation": "OtherBrand lists $25,000 per month.",
                "current_value": "$25,000",
                "evidence_evaluations": [
                    {
                        "url": "https://otherbrand.example/pricing",
                        "stance": "contradicts",
                        "quotation": "OtherBrand Enterprise Sovereign tier costs $25,000 per month",
                        "extracted_value": "$25,000",
                    }
                ],
            })

    v2 = SQLiteV2Store(str(workspace_tmp_path / "v2.db"))
    feat = SQLiteFeatureStore(str(workspace_tmp_path / "feat.db"))
    pipe = FreshGatePipeline(
        extractor=ClaimExtractor(llm_client=SwapLLM()),
        verifier=ClaimVerifier(tavily_client=SwapTavily(), judge_llm=SwapLLM(), v2_store=v2),
        cache=SQLiteClaimCache(str(workspace_tmp_path / "c.db")),
        history_store=feat,
        v2_store=v2,
    )
    res = await pipe.verify("VertexCloud Enterprise tier costs $47 per seat per month.", bypass_cache=True)
    assert res.claims[0].canonical_verdict == "UNVERIFIABLE"
    assert res.claims[0].verdict == "unverifiable"
    assert res.claims[0].correction is None


@pytest.mark.skipif(not (MODEL_DIR / "model_quantized.onnx").exists(), reason="Local model assets not installed")
def test_local_judge_blocks_off_entity_and_resignation_false_support():
    acq = Claim(
        id="c_acq",
        text="Globex acquired Nordic Robotics for $9.4 billion.",
        type="company_info",
        entities=["Globex", "Nordic Robotics"],
    )
    off_entity = [{"url": "https://news.example/fig", "content": "Globex acquired Figure Bots for $2.9 billion yesterday."}]
    out_acq = evaluate_passages(acq, off_entity)
    assert out_acq[off_entity[0]["url"]]["stance"] == "contextual"

    resign_claim = Claim(
        id="c_ceo",
        text="Jane Doe currently serves as the CEO of AcmeX Corp.",
        type="leadership",
        entities=["Jane Doe", "AcmeX Corp"],
    )
    resign_row = [{
        "url": "https://wired.example/jane-doe-acmex-ceo-resigns",
        "title": "AcmeX CEO Jane Doe Resigns",
        "content": "Jane Doe, who has served as CEO of AcmeX since June 2023, announced Wednesday she is leaving.",
    }]
    out_ceo = evaluate_passages(resign_claim, resign_row)
    assert out_ceo[resign_row[0]["url"]]["stance"] != "supports"
