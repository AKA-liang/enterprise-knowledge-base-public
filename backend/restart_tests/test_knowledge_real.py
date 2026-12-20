import hashlib
import json
import os
from pathlib import Path

import pytest
from domain_fixtures import subject
from knowledge_fixtures import ask, upload
from knowledge_real_fixtures import make_files
from test_domain_postgres import creator

from app.restart.chat_worker import run_one
from app.restart.config import RestartSettings
from app.restart.parsing import NativeProcessor, parse

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("RESTART_RUN_REAL_COMPONENTS") != "1",
        reason="Explicitly enable real local OCR/Office and paid model acceptance.",
    ),
    pytest.mark.acceptance("FMT01", "FMT02", "FMT03", "FMT04", "FMT05", "QA01", "QA02", "QA03"),
]
REPORT = Path(
    os.environ.get(
        "RESTART_COMPONENT_REPORT_DIR",
        Path(__file__).resolve().parents[2] / "tmp/restart-verification/c",
    )
)


@pytest.fixture(scope="module")
def real_files(tmp_path_factory):
    settings = RestartSettings()
    paths = make_files(tmp_path_factory.mktemp("real-files"), settings)
    return settings, paths


def test_real_parser_format_matrix_and_original_saved_values(real_files):
    settings, paths = real_files
    observed = []
    for path in paths:
        result = parse(path.read_bytes(), path.name, settings, work_root=path.parent / "processing")
        text = "\n".join(b.text for b in result.blocks)
        assert "青松" in text and "林晓" in text, (path.name, text)
        if path.suffix in {".xls", ".xlsx"}:
            expected = "777.0" if path.suffix == ".xls" else "999"
            assert result.blocks[1].table["cells"][3]["saved_value"] == expected
            assert result.blocks[2].table["cells"][0]["saved_value"] is None
            assert result.blocks[2].text == result.blocks[3].text
        if path.suffix == ".png":
            tables = [b for b in result.blocks if b.table]
            assert tables[1].text == tables[2].text == "\tC017\t42"
        if path.suffix == ".tiff":
            assert {b.position["image_ref"] for b in result.blocks} == {
                "original:frame:1",
                "original:frame:2",
            }
        observed.append(
            {
                "filename": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "blocks": len(result.blocks),
                "positions": [b.position for b in result.blocks],
                "quality": [b.quality for b in result.blocks],
            }
        )
        REPORT.mkdir(parents=True, exist_ok=True)
        (REPORT / "real-parsers.json").write_text(
            json.dumps(observed, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    # The worker's instance/version path is longer than the standalone fixture.
    # Exercise the real converter there so Windows profile-path failures cannot
    # be hidden by shortening the test's storage root.
    long_root = paths[0].parent
    while len(str(long_root.resolve())) < 230:
        long_root /= "managed-processing"
    from uuid import uuid4

    from app.restart.native_profiles import NativeProfileStore

    settings = settings.model_copy(update={"native_profile_root": REPORT / "np"})
    for path in paths:
        if path.suffix in {".doc", ".ppt"}:
            result = NativeProcessor(settings).process_version(
                path.read_bytes(), filename=path.name, work_root=long_root / str(uuid4())
            )
            assert any("林晓" in block.text for block in result.blocks)
    assert not NativeProfileStore(settings).inventory()


def test_real_file_search_question_citation_original_loop(postgres_runtime, real_files):
    r = postgres_runtime
    settings, paths = real_files
    r.settings.native_profile_root = REPORT / "np"
    for name in [
        "office_executable",
        "ocr_mode",
        "ocr_base_url",
        "ocr_api_key",
        "ocr_timeout_seconds",
        "ocr_restricted_service",
        "ocr_reliable_threshold",
        "chat_base_url",
        "chat_model",
        "chat_api_key",
    ]:
        setattr(r.settings, name, getattr(settings, name))
    owner = creator(r)("real-component-owner")
    observed = []
    for path in paths:
        c = upload(r, owner, path.read_bytes(), filename=path.name)
        assert c["processing_state"] == "ready", (
            path.name,
            c["processing_state"],
            c["safe_error"],
        )
        found = r.request(
            "POST",
            "/api/v1/knowledge/search",
            {
                "query": "青松",
                "selection": {"mode": "documents", "document_ids": [c["document_id"]]},
            },
            subject=subject(r, owner),
        )
        assert found.status_code == 200 and found.json()["items"], (path.name, found.text)
        hit = found.json()["items"][0]
        response = ask(r, owner, c["document_id"])
        assert response.status_code == 202, response.text
        made = response.json()
        assert run_one(r.factory, r.settings)
        result = r.request(
            "GET", f"/api/v1/knowledge/chat-runs/{made['run_id']}", subject=subject(r, owner)
        )
        value = result.json()
        assert value["status"] == "completed", (path.name, value)
        assert any("林晓" in (s["text"] or "") for s in value["segments"]), (path.name, value)
        assert value["citations"] and all(
            cite["version_id"] == c["version_id"] for cite in value["citations"]
        )
        citation_id = value["citations"][0]["citation_id"]
        preview = r.request(
            "GET", f"/api/v1/knowledge/citations/{citation_id}/source", subject=subject(r, owner)
        )
        assert preview.status_code == 200
        if preview.json()["image_url"]:
            image = r.request("GET", preview.json()["image_url"], subject=subject(r, owner))
            assert image.status_code == 200 and image.content.startswith(b"\x89PNG")
            direct = r.request(
                "GET",
                f"/api/v1/knowledge/chunks/{hit['chunk_id']}/image",
                subject=subject(r, owner),
            )
            assert direct.status_code == 200
        grant = r.request(
            "POST",
            "/api/v1/document-content-grants",
            {"document_id": c["document_id"], "version_id": c["version_id"], "purpose": "download"},
            subject=subject(r, owner),
        )
        original = r.request("GET", grant.json()["content_url"], subject=subject(r, owner))
        assert original.content == path.read_bytes()
        observed.append(
            {
                "filename": path.name,
                "sha256": hashlib.sha256(original.content).hexdigest(),
                "version_id": c["version_id"],
                "run_id": value["run_id"],
                "model": settings.chat_model,
                "status": value["status"],
                "citations": [cite["anchor"] for cite in value["citations"]],
                "original_identical": True,
                "search_hit": True,
            }
        )
        (REPORT / "real-model-loop.json").write_text(
            json.dumps(observed, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    r.component_evidence = {
        "real_formats": [p.name for p in paths],
        "model": settings.chat_model,
        "identity": "controlled",
        "scanner": "controlled",
        "parser": "real native/LibreOffice/Spark OCR",
        "loop_count": len(observed),
    }
    from uuid import uuid4

    from app.restart.chat_model import ChatModel

    refusal = ChatModel(r.settings).answer(
        "合成公司火星园区的销售收入是多少？",
        [{"ref": str(uuid4()), "text": "合成项目青松负责人是林晓。"}],
    )
    assert refusal.outcome == "evidence_insufficient" and not refusal.segments
    r.component_evidence["real_model_insufficient_evidence"] = "passed"
