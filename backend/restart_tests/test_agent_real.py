import json
import os
import subprocess
from pathlib import Path

import pytest
from agent_real_fixtures import agent_server
from domain_fixtures import subject
from knowledge_fixtures import ask, upload
from test_domain_postgres import creator
from test_file_intake import ControlledScanner
from test_knowledge import read_run
from test_web import save
from web_fixtures import configure_web, web_source

from app.restart import chat_worker, file_worker
from app.restart.config import RestartSettings


@pytest.mark.skipif(
    os.environ.get("RESTART_RUN_AGENT_CLIENT") != "1",
    reason="Enable isolated official MCP client validation.",
)
@pytest.mark.acceptance("EXT01", "EXT04", "LIFE04", "API04")
def test_official_mcp_client_actual_http_upload_native_read_and_cleanup(postgres_runtime, tmp_path):
    r = postgres_runtime
    owner = creator(r)("sdk-owner")
    root = Path(__file__).resolve().parents[2]
    python = Path(
        os.environ.get(
            "RESTART_AGENT_CLIENT_PYTHON", root / "tmp/restart-tools/mcp-client/Scripts/python.exe"
        )
    )
    assert python.is_file(), "Install the isolated pinned MCP client or provide its interpreter."
    with web_source() as source, agent_server(r) as url:
        configure_web(r, source)
        output = tmp_path / "official-client.json"
        process = subprocess.run(
            [
                str(python),
                str(root / "backend/scripts/verify_restart_agent_client.py"),
                "--api-url",
                url,
                "--subject",
                subject(r, owner),
                "--report",
                str(output),
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert process.returncode == 0, process.stdout + process.stderr[-4000:]
        receipt = json.loads(output.read_text(encoding="utf-8"))
        assert receipt["sdk_version"] == "1.26.0" and receipt["cleanup_complete"]
        assert source.requests[0]["body"]["query"] == "员工主动关键词 WEB017"
        assert len(source.requests) == 1
        report = Path(os.environ.get("RESTART_E_REPORT_DIR", root / "tmp/restart-verification/e"))
        report.mkdir(parents=True, exist_ok=True)
        (report / "official-mcp-client.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        r.component_evidence = {
            "parser": "native text via durable file worker; controlled scan",
            "agent_client": "official mcp==1.26.0",
            "transport": "actual loopback HTTP",
        }


@pytest.mark.skipif(
    os.environ.get("RESTART_RUN_REAL_COMPONENTS") != "1",
    reason="Enable retained paid model validation.",
)
@pytest.mark.acceptance("EXT01", "EXT02", "QA01", "QA02", "QA03", "API04")
def test_retained_model_web_internal_citations_and_saved_page_loop(postgres_runtime):
    r = postgres_runtime
    configured = RestartSettings()
    for field in ("chat_base_url", "chat_model", "chat_api_key"):
        setattr(r.settings, field, getattr(configured, field))
    owner = creator(r)("web-real-owner")
    upload(r, owner, "青松内部规定：项目例会每周一召开。".encode())
    with web_source() as source:
        configure_web(r, source)
        created = ask(
            r,
            owner,
            question="青松项目的内部例会日和网络资料联系人分别是什么？",
            scope="documents",
            web={"enabled": True, "keywords": ["青松网络指引"]},
        )
        assert created.status_code == 202, created.text
        assert chat_worker.run_one(r.factory, r.settings)
        view = read_run(r, owner, created.json())
        assert view["status"] == "completed", view["safe_error"]
        body = "".join(s["text"] or "" for s in view["segments"])
        assert "周一" in body and "周宁" in body, body
        assert {c["source_kind"] for c in view["citations"]} == {"document", "web"}
        assert source.requests[0]["body"]["query"] == "青松网络指引"
        assert "周一" not in json.dumps(source.requests)
        web_ref = next(
            c["web_result"]["id"] for c in view["citations"] if c["source_kind"] == "web"
        )
        saved = save(r, owner, web_ref).json()
        assert saved["status"] == "intake_pending", saved
        assert file_worker.run_one(r.factory, r.settings, scanner=ControlledScanner())
        assert file_worker.run_one(r.factory, r.settings)
        source.status = 404
        saved_question = ask(r, owner, saved["document_id"], question="完整末段标记是什么？")
        assert saved_question.status_code == 202, saved_question.text
        assert chat_worker.run_one(r.factory, r.settings)
        saved_view = read_run(r, owner, saved_question.json())
        assert saved_view["status"] == "completed", saved_view["safe_error"]
        assert "PAGE-END-017" in "".join(s["text"] or "" for s in saved_view["segments"])
        assert any(
            (c.get("web_source") or {}).get("url") == source.url for c in saved_view["citations"]
        )
        assert len(source.requests) == 2
        report = Path(
            os.environ.get(
                "RESTART_E_REPORT_DIR",
                Path(__file__).resolve().parents[2] / "tmp/restart-verification/e",
            )
        )
        report.mkdir(parents=True, exist_ok=True)
        (report / "retained-model-web-loop.json").write_text(
            json.dumps(
                {
                    "model": configured.chat_model,
                    "status": view["status"],
                    "source_kinds": sorted({c["source_kind"] for c in view["citations"]}),
                    "internal_and_web_answer_checked": True,
                    "outbound_query_checked": True,
                    "saved_page_model_loop_after_source_failure": True,
                    "request_id": created.headers["X-Request-ID"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        r.component_evidence = {
            "parser": "native synthetic text; controlled scan",
            "model": configured.chat_model,
            "web": "actual synthetic HTTP source",
        }
