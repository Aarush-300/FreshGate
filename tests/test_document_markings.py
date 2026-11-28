from io import BytesIO
import json
from unittest.mock import AsyncMock

from docx import Document
import pytest

from core.extractor import ClaimExtractor, extract_text_from_file_bytes
from core.local_judge import MODEL_DIR, _lifecycle_passage, evaluate_passages
from core.models import Claim


@pytest.mark.asyncio
async def test_extractor_does_not_move_dates_between_sentences():
    source = "The station opened in 2007. The observatory joined the network at its launch."
    items = [
        {"text": "The station opened in 2007.", "source_sentence": 1, "type": "dated_event"},
        {"text": "The observatory joined the network in 2007.", "source_sentence": 2,
         "type": "dated_event", "temporal_anchor": "2007"},
    ]
    client = AsyncMock()
    client.complete.return_value = json.dumps(items)
    result = await ClaimExtractor(llm_client=client).extract_document(source)
    assert result.claims[1].text == "The observatory joined the network at its launch."
    assert result.claims[1].temporal_anchor is None


@pytest.mark.asyncio
async def test_document_recovers_an_omitted_statement_in_input_order():
    client = AsyncMock()
    client.complete.return_value = json.dumps([
        {"text": "The tram opened in 2017.", "source_sentence": 2, "type": "dated_event"}
    ])
    result = await ClaimExtractor(llm_client=client).extract_document(
        "The network has five lines. The tram opened in 2017."
    )
    assert result.status == "partial"
    assert [c.source_sentence for c in result.claims] == [1, 2]
    assert result.claims[0].text == "The network has five lines."


@pytest.mark.asyncio
async def test_word_upload_keeps_table_order_and_survives_extractor_timeout():
    doc = Document()
    doc.add_paragraph("The station opened in 2007.")
    cells = doc.add_table(rows=1, cols=2).rows[0].cells
    cells[0].text, cells[1].text = "Transit", "The station has two platforms."
    doc.add_paragraph("The station is near the river.")
    buf = BytesIO()
    doc.save(buf)
    text = extract_text_from_file_bytes(buf.getvalue(), "report.docx")
    assert text.splitlines()[1] == "Transit | The station has two platforms."
    client = AsyncMock()
    client.complete.side_effect = TimeoutError("unavailable")
    result = await ClaimExtractor(llm_client=client).extract_from_file(buf.getvalue(), "report.docx")
    assert [c.text for c in result.claims] == text.splitlines()
    assert result.status == "partial"


def test_lifecycle_passage_uses_the_matching_product_row_and_column():
    body = "| Version | First release | End of support |\n|--|--|--|\n| 3 | May 6, 2020 | May 6, 2024 |\n| 4 | May 6, 2024 | May 6, 2028 |"
    claim = "The first release of Atlas 4 was on May 6, 2020."
    ev = _lifecycle_passage(claim, body, "https://atlas.example/support")
    assert "May 6, 2024" in ev[0] and ev[1].startswith("| 4 |")
    assert _lifecycle_passage(claim, body, "https://different.example/support") is None
    assert _lifecycle_passage("Atlas 3 was supported on May 6, 2024.", body, "https://atlas.example/support") is None


@pytest.mark.skipif(not (MODEL_DIR / "model_quantized.onnx").exists(), reason="Local model assets not installed")
def test_local_model_grounds_a_paraphrase_and_ignores_unrelated_material():
    claim = Claim(id="test", text="The Alpine museum is closed on Mondays.", type="other", entities=["Alpine"])
    relevant = "Visitors cannot enter the Alpine museum on Mondays because it is closed."
    rows = [{"url": "https://museum.example/hours", "content": relevant},
            {"url": "https://station.example/info", "content": "The station has three platforms."}]
    result = evaluate_passages(claim, rows)
    assert result[rows[0]["url"]]["stance"] == "supports"
    assert result[rows[0]["url"]]["quotation"] == relevant
    assert result[rows[1]["url"]]["stance"] == "contextual"
