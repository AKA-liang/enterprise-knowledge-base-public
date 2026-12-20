import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from knowledge_fixtures import package, parser_settings, workbook
from PIL import Image, ImageDraw

from app.core.errors import ApiError
from app.restart.chat_model import ChatModel
from app.restart.knowledge_schemas import SourceAnchor
from app.restart.parsing import ParseLimited, bound_blocks, cell, parse
from app.restart.parsing_images import regions

pytestmark = pytest.mark.acceptance("FMT01", "FMT02", "FMT03", "FMT04", "FMT05", "FMT06", "M01")


def test_xlsx_original_caches_empty_cells_repeated_rows_zero_and_positions():
    result = parse(workbook(), "source.xlsx", parser_settings())
    assert len(result.blocks) == 4
    first, cached, missing, zero = result.blocks
    assert first.table["cells"][0]["saved_value"] is None
    assert cached.table["cells"][0]["address"] == "A2"
    assert cached.table["cells"][1]["saved_value"] == "42"
    assert cached.table["cells"][2]["formula"] == "=B2*2"
    assert cached.table["cells"][2]["saved_value"] == "84"
    assert missing.table["cells"][1]["saved_value"] == "42"
    assert missing.table["cells"][2]["cached_result_state"] == "missing"
    assert "缺少已保存结果" in missing.text
    assert zero.table["cells"][1]["display_text"] == "0"
    rows = bound_blocks(result, str(uuid4()), str(uuid4()))
    assert rows[1]["anchor"]["cell_range"] == "A2:C2"
    assert rows[1]["anchor"]["sheet"] == "原始台账"
    assert cell(False, "boolean")["display_text"] == "False"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gb18030"])
def test_plain_encoding_and_original_empty_line_positions(encoding):
    result = parse("第一段\n\n第三段".encode(encoding), "original.txt", parser_settings())
    assert [b.position["line_start"] for b in result.blocks] == [1, 3]
    assert result.blocks[1].text == "第三段"


def test_docx_table_paragraphs_keep_duplicates_and_header_positions():
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    data = package(
        {
            "word/document.xml": f'<w:document xmlns:w="{w}"><w:body><w:tbl>'
            "<w:tr><w:tc><w:p/></w:tc><w:tc><w:p><w:r><w:t>重复</w:t></w:r></w:p>"
            "</w:tc></w:tr><w:tr><w:tc><w:p/></w:tc><w:tc><w:p><w:r><w:t>重复</w:t>"
            "</w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>",
            "word/header1.xml": f'<w:hdr xmlns:w="{w}"><w:p><w:r><w:t>页眉</w:t>'
            "</w:r></w:p></w:hdr>",
        }
    )
    result = parse(data, "table.docx", parser_settings())
    assert [b.text for b in result.blocks] == ["重复", "重复", "页眉"]
    assert [b.position["paragraph_start"] for b in result.blocks[:2]] == [2, 4]
    assert "header1" in result.blocks[-1].position["block_path"]


def test_ocr_grid_under_heading_preserves_empty_first_column_and_duplicate_rows(monkeypatch):
    image = Image.new("RGB", (1000, 500), "white")
    draw = ImageDraw.Draw(image)
    for y in (200, 280, 360):
        draw.line((20, y, 980, y), fill="black", width=2)
    for x in (20, 500, 980):
        draw.line((x, 200, x, 360), fill="black", width=2)
    monkeypatch.setattr(
        "app.restart.parsing_images.recognize",
        lambda *_: (
            [
                {"text": "42", "bbox": [550, 210, 650, 250], "confidence": 0.99},
                {"text": "42", "bbox": [550, 290, 650, 330], "confidence": 0.3},
                {"text": "标题", "bbox": [30, 30, 300, 70], "confidence": 0.99},
            ],
            "controlled-ocr",
        ),
    )
    rows = regions(image, parser_settings())
    assert [r.text for r in rows] == ["\t42", "\t42", "标题"]
    assert rows[0].table["cells"][0]["saved_value"] == ""
    assert [r.quality for r in rows] == ["reliable", "uncertain", "reliable"]


@pytest.mark.parametrize("bbox", [[-1, 0, 2, 2], [2, 0, 1, 2], [0, 0, float("nan"), 2]])
def test_source_anchor_rejects_invalid_original_regions(bbox):
    with pytest.raises(ValueError):
        SourceAnchor(
            document_id=uuid4(),
            version_id=uuid4(),
            kind="image_region",
            image_ref="original:frame:1",
            image_width=100,
            image_height=100,
            bbox=bbox,
        )


def test_old_office_unavailable_is_limited_and_invalid_xml_is_not_silently_ready():
    with pytest.raises(ParseLimited, match="OFFICE_CONVERTER_UNAVAILABLE"):
        parse(b"old-doc", "old.doc", parser_settings())
    with pytest.raises(ParseLimited, match="PARSER_RESOURCE_LIMIT"):
        parse(
            package({"word/document.xml": "<!DOCTYPE doc><doc/>"}), "unsafe.docx", parser_settings()
        )


@pytest.mark.acceptance("P04", "SC06")
def test_office_temporary_files_stay_in_managed_processing_directory(tmp_path, monkeypatch):
    global_area, managed = tmp_path / "global-temp", tmp_path / "managed"
    global_area.mkdir()
    for name in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(name, str(global_area))
    executable = tmp_path / "controlled-converter"
    executable.write_bytes(b"controlled peer; never executed")
    converted = []

    def converter(command, **kwargs):
        environment = kwargs.get("env") or os.environ
        for name in ("TMP", "TEMP", "TMPDIR"):
            temporary = Path(environment[name])
            temporary.mkdir(parents=True, exist_ok=True)
            (temporary / ("private-" + name + ".bin")).write_bytes(b"private temporary copy")
        output = command[command.index("--convert-to") + 1]
        destination = Path(command[command.index("--outdir") + 1]) / ("original." + output)
        if output == "docx":
            document = (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>private fixture</w:t></w:r></w:p></w:body></w:document>"
            )
            destination.write_bytes(package({"word/document.xml": document}))
        else:
            destination.write_text(
                '<o:document xmlns:o="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:t="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                "<o:body><o:text><t:p>private fixture</t:p></o:text></o:body></o:document>",
                encoding="utf-8",
            )
        converted.append(output)

    monkeypatch.setattr("app.restart.parsing_office.subprocess.run", converter)
    settings = parser_settings()
    settings.office_executable = executable
    result = parse(
        b"controlled legacy input",
        "source.doc",
        settings,
        work_root=managed,
    )
    assert result.blocks[0].text == "private fixture" and converted == ["docx", "fodt"]
    assert list(global_area.iterdir()) == [] and list(managed.iterdir()) == []


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_pdf_source_boxes_match_the_original_page_preview(rotation):
    import pymupdf

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=320, height=200)
        page.insert_text((40, 60), "Rotated source C017", fontsize=18)
        page.set_rotation(rotation)
        expected = list(
            (pymupdf.Rect(page.get_text("blocks")[0][:4]) * page.rotation_matrix) & page.rect
        )
        result = parse(pdf.tobytes(), "rotated.pdf", parser_settings())
        assert result.blocks[0].position["bbox"] == pytest.approx(expected)
        assert result.blocks[0].position["rotation"] == rotation
        assert "C017" in result.blocks[0].text


@pytest.mark.parametrize(
    "mode", ["json", "sse_full", "sse_delta", "sse_partial", "bad_ref", "http_failure"]
)
def test_gateway_json_and_sse_require_confirmed_grounded_result(runtime, mode):
    s = runtime.settings.model_copy(
        update={
            "chat_base_url": "https://test.invalid/v1",
            "chat_model": "test-model",
            "chat_api_key": __import__("pydantic").SecretStr("test-only"),
        }
    )
    ref = str(uuid4())
    text = json.dumps(
        {
            "outcome": "completed",
            "segments": [
                {
                    "kind": "excerpt",
                    "text": "42",
                    "source_refs": [str(uuid4()) if mode == "bad_ref" else ref],
                }
            ],
        }
    )

    def transport(request):
        assert json.loads(request.content)["stream"] is False
        envelope = {
            "choices": [{"index": 0, "message": {"content": text}, "finish_reason": "stop"}]
        }
        if mode.startswith("sse"):
            if mode == "sse_delta":
                envelope["choices"][0]["delta"] = envelope["choices"][0].pop("message")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="data: "
                + json.dumps(envelope)
                + "\n\n"
                + ("" if mode == "sse_partial" else "data: [DONE]\n\n"),
            )
        return httpx.Response(503 if mode == "http_failure" else 200, json=envelope)

    adapter = ChatModel(s, transport=httpx.MockTransport(transport))
    if mode in {"sse_partial", "bad_ref", "http_failure"}:
        with pytest.raises(ApiError):
            adapter.answer("query", [{"ref": ref, "text": "42"}])
    else:
        assert adapter.answer("query", [{"ref": ref, "text": "42"}]).outcome == "completed"
