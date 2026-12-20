"""Measured project-document baseline and an isolated encrypted recovery drill."""

import hashlib
import json
import math
import platform
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter, sleep
from uuid import uuid4

from domain_fixtures import subject
from fastapi.testclient import TestClient
from model_metering import run_metered_chat
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from test_domain_postgres import creator

from app.restart.application import create_app
from app.restart.backup_keys import rotate_keys
from app.restart.backups import create_backup, read_backup
from app.restart.config import RestartSettings
from app.restart.database import create_database, sessions
from app.restart.models import Document, ParsedChunk
from app.restart.private_files import restrict_new
from app.restart.recovery import open_recovery, replay_current, restore_backup
from scripts.export_restart_case_runs import source_manifest

ROOT = Path(__file__).resolve().parents[2]
CASES = [
    (
        "task_ttl",
        "智能体任务从创建起最多保留多久？反复读取会延长吗？",
        "30分钟|半小时|1800秒",
        "创建后最长30分钟",
    ),
    ("download_ttl", "智能体拿到的原件下载链接最长有效多久？", "5分钟|300秒", "链接最长5分钟"),
    ("tool_rate", "开发起始限额中，每个实际账号每分钟最多调用多少次工具？", "60次", "每分钟60次"),
    (
        "active_tasks",
        "开发起始限额允许每个实际账号最多同时有几个未结束任务？",
        "3个|三个",
        "最多3个未结束任务",
    ),
    ("upload_size", "智能体代员工上传时，单份原件上限是多少？", "64mib", "64mib"),
    ("backup_cipher", "新建本地全量备份使用什么加密算法？", "aes-256-gcm|aes256gcm", "aes-256-gcm"),
]


def compact(value):
    return "".join(value.casefold().split()).replace("*", "")


def latency(values):
    if not values or any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError("Actual finite timing observations are required.")
    ordered = sorted(values)
    return {
        "n": len(values),
        "p50_ms": round(ordered[math.ceil(len(values) * 0.5) - 1], 3),
        "p95_ms": round(ordered[math.ceil(len(values) * 0.95) - 1], 3),
        "max_ms": round(ordered[-1], 3),
        "method": "nearest_rank",
    }


def report_directory():
    folder = ROOT / "tmp/restart-f-local/components" / uuid4().hex
    folder.mkdir(parents=True)
    restrict_new(folder)
    return folder


def parsed_lines(runtime, corpus, snapshot):
    total = 0
    with runtime.factory() as db:
        for item in corpus["items"]:
            original = (snapshot / item["path"]).read_text(encoding="utf-8-sig").splitlines()
            doc = db.get(Document, item["document_id"])
            rows = list(
                db.scalars(
                    select(ParsedChunk)
                    .where(ParsedChunk.generation_id == doc.current_generation_id)
                    .order_by(ParsedChunk.ordinal)
                )
            )
            actual = {}
            for row in rows:
                anchor = row.anchor
                assert anchor["version_id"] == item["version_id"]
                actual[anchor["line_start"]] = actual.get(anchor["line_start"], "") + row.body
            expected = {i: line for i, line in enumerate(original, 1) if line.strip()}
            assert actual == expected, item["path"]
            total += len(expected)
    return total


def assert_originals(request, corpus):
    for item in corpus["items"]:
        grant = request(
            "POST",
            "/api/v1/document-content-grants",
            {
                "document_id": item["document_id"],
                "version_id": item["version_id"],
                "purpose": "download",
            },
        )
        assert grant.status_code == 201, grant.status_code
        original = request("GET", grant.json()["content_url"])
        assert original.status_code == 200
        assert hashlib.sha256(original.content).hexdigest() == item["sha256"]


def assert_private_boundaries(runtime, corpus):
    actors = [
        creator(runtime)("corpus-other-employee"),
        creator(runtime)("corpus-other-customer", kind="customer"),
    ]
    assert runtime.client.post("/api/v1/public/sessions").status_code == 201
    rate_limited = 0
    for item in corpus["items"]:
        for actor in actors:
            denied = runtime.request(
                "POST",
                "/api/v1/document-content-grants",
                {
                    "document_id": item["document_id"],
                    "version_id": item["version_id"],
                    "purpose": "download",
                },
                subject=subject(runtime, actor),
            )
            assert (
                denied.status_code == 404 and denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
            )
        path = f"/api/v1/public/documents/{item['document_id']}"
        public = runtime.client.get(path)
        if public.status_code == 429:
            assert public.json()["error"]["code"] == "PUBLIC_RATE_LIMIT"
            rate_limited += 1
            # Respect the real visitor window instead of raising its configured limit.
            sleep(runtime.settings.public_window_seconds + 0.1)
            public = runtime.client.get(path)
        assert public.status_code == 404, (public.status_code, public.json().get("error"))
    return {
        "employee_denied": corpus["count"],
        "customer_denied": corpus["count"],
        "visitor_denied": corpus["count"],
        "private_documents": corpus["count"],
        "rate_limit_windows_respected": rate_limited,
    }


def verify_project_citation(runtime, citation, item, snapshot, alternatives):
    assert citation["version_id"] == item["version_id"]
    response = runtime.request(
        "GET", f"/api/v1/knowledge/citations/{citation['citation_id']}/source"
    )
    assert response.status_code == 200
    source = response.json()["source"]
    assert source["document_id"] == item["document_id"]
    assert source["version_id"] == item["version_id"]
    anchor = source["anchor"]
    original = (snapshot / item["path"]).read_text(encoding="utf-8-sig").splitlines()
    assert source["text"] in "\n".join(original[anchor["line_start"] - 1 : anchor["line_end"]])
    return {
        "citation_id": citation["citation_id"],
        "path": item["path"],
        "version_id": item["version_id"],
        "anchor": anchor,
        "expected_value_supported": any(
            compact(term) in compact(source["text"]) for term in alternatives.split("|")
        ),
    }


def answer_citations(value):
    references = {ref for segment in value["segments"] for ref in segment["source_refs"]}
    indexed = {citation["citation_id"]: citation for citation in value["citations"]}
    assert references and references <= indexed.keys(), "Answer references must exist."
    return [citation for citation in value["citations"] if citation["citation_id"] in references]


def measure_quality(runtime, corpus, snapshot, folder, report):
    settings = RestartSettings()
    for name in [
        "chat_model",
        "chat_base_url",
        "chat_api_key",
        "chat_timeout_seconds",
        "chat_restricted_service",
    ]:
        setattr(runtime.settings, name, getattr(settings, name))
    expected_docs = {entry["document_id"]: entry for entry in corpus["items"]}
    report["model"] = settings.chat_model
    report["quality_cases"] = []
    for identity, question, alternatives, needle in CASES:
        search = runtime.request("POST", "/api/v1/knowledge/search", {"query": question})
        assert search.status_code == 200
        hits = search.json()["items"]
        # All-scope rank is a measurement, not an invented acceptance threshold.
        expected_path = (
            "docs/LOCAL_SECURITY_AND_RECOVERY.md"
            if identity == "backup_cipher"
            else "docs/AGENT_INTEGRATION.md"
        )
        rank = next(
            (
                i
                for i, hit in enumerate(hits, 1)
                if expected_docs[hit["document_id"]]["path"] == expected_path
                and compact(needle) in compact(hit["text"])
            ),
            None,
        )
        started = perf_counter()
        created = runtime.request(
            "POST", "/api/v1/knowledge/chat-runs", {"question": question, "scope": "documents"}
        )
        assert created.status_code == 202
        assert run_metered_chat(runtime.factory, runtime.settings, folder / "model-usage.jsonl")
        value = runtime.request(
            "GET", f"/api/v1/knowledge/chat-runs/{created.json()['run_id']}"
        ).json()
        answer = "".join(segment["text"] or "" for segment in value["segments"])
        outcome = {
            "case_id": identity,
            "status": value["status"],
            "safe_error": value["safe_error"],
            "answer_sha256": hashlib.sha256(answer.encode()).hexdigest(),
            "expected_value_found": any(
                compact(term) in compact(answer) for term in alternatives.split("|")
            ),
            "canonical_source_hit_rank": rank,
            "user_visible_answer_ms": round((perf_counter() - started) * 1000, 3),
            "citations": [],
        }
        report["quality_cases"].append(outcome)
        save_report(folder, report)
        if value["status"] != "completed" or not outcome["expected_value_found"]:
            (folder / f"{identity}-failed-result.json").write_text(
                json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        assert value["status"] == "completed", (identity, value["status"], value["safe_error"])
        assert outcome["expected_value_found"], identity
        assert value["citations"]
        for citation in answer_citations(value):
            item = expected_docs[citation["document_id"]]
            outcome["citations"].append(
                verify_project_citation(runtime, citation, item, snapshot, alternatives)
            )
        verified = {citation["citation_id"]: citation for citation in outcome["citations"]}
        factual_segments = [
            segment
            for segment in value["segments"]
            if any(
                compact(term) in compact(segment["text"] or "") for term in alternatives.split("|")
            )
        ]
        outcome["expected_value_cited"] = bool(factual_segments) and all(
            any(verified[ref]["expected_value_supported"] for ref in segment["source_refs"])
            for segment in factual_segments
        )
        save_report(folder, report)
        assert outcome["expected_value_cited"], identity
    missing = runtime.request(
        "POST",
        "/api/v1/knowledge/chat-runs",
        {"question": "开发文档中未记载的项目玄鹭-915负责人是谁？", "scope": "documents"},
    )
    assert missing.status_code == 202
    assert run_metered_chat(runtime.factory, runtime.settings, folder / "model-usage.jsonl")
    refused = runtime.request(
        "GET", f"/api/v1/knowledge/chat-runs/{missing.json()['run_id']}"
    ).json()
    report["insufficient_evidence"] = {
        "status": refused["status"],
        "safe_error": refused["safe_error"],
    }
    save_report(folder, report)
    assert refused["status"] == "evidence_insufficient" and not refused["segments"]
    observations = [
        json.loads(line)
        for line in (folder / "model-usage.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    report["model_usage"] = {
        "calls_observed": len(observations),
        "calls_reporting_usage": sum(item.get("usage") is not None for item in observations),
        "reported_total_tokens": sum(
            item["usage"].get("total_tokens", 0) for item in observations if item.get("usage")
        )
        if all(item.get("usage") and "total_tokens" in item["usage"] for item in observations)
        else None,
        "estimated_cost": None,
        "reason": "pricing_and_budget_not_fixed",
        "provider_ttft_ms": None,
        "ttft_reason": "configured_non_streaming_request",
    }


def measure_search(runtime):
    def once(_):
        started = perf_counter()
        response = runtime.request(
            "POST", "/api/v1/knowledge/search", {"query": "智能体任务下载链接"}
        )
        assert response.status_code == 200 and response.json()["items"]
        return (perf_counter() - started) * 1000

    observations = {}
    for concurrency in [1, 4]:
        started = perf_counter()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            values = list(pool.map(once, range(20)))
        observations[str(concurrency)] = {
            **latency(values),
            "elapsed_seconds": round(perf_counter() - started, 3),
            "transport": "in_process_http",
        }
    return observations


def recovery_drill(runtime, corpus, folder):
    source_url = make_url(runtime.settings.database_url.get_secret_value())
    if (
        source_url.host != "127.0.0.1"
        or not (source_url.database or "").startswith("rag_restart_test")
        or not re.fullmatch(
            r"-csearch_path=restart_test_[a-f0-9]{32}", source_url.query.get("options", "")
        )
    ):
        raise ValueError("Recovery drills require an owned disposable test schema.")
    schema = "restart_test_restore_" + uuid4().hex
    admin = create_engine(source_url.difference_update_query(["options"]), hide_parameters=True)
    target_engine = None
    started = perf_counter()
    with runtime.factory.begin() as db:
        backup_id = create_backup(db, runtime.settings).id
    backup_ms = (perf_counter() - started) * 1000
    old_manifest, _ = read_backup(runtime.settings, backup_id)
    rotate_keys(runtime.settings)
    assert read_backup(runtime.settings, backup_id)[0] == old_manifest
    target = runtime.settings.model_copy(
        update={
            "database_url": runtime.settings.database_url.__class__(
                source_url.update_query_dict(
                    {"options": f"-csearch_path={schema}"}
                ).render_as_string(hide_password=False)
            ),
            "data_root": folder / "restored/data",
            "native_profile_root": folder / "restored/native",
            "agent_cache_root": folder / "restored/agent",
            "control_root": runtime.settings.facts_root.parent,
            "backup_root": runtime.settings.backups_root.parent,
        }
    )
    try:
        with admin.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{schema}"'))
        started = perf_counter()
        run_id = restore_backup(runtime.settings, target, backup_id)
        target_engine = create_database(target)
        factory = sessions(target_engine)
        replay_current(factory, target, run_id)
        open_recovery(factory, target, run_id, runtime.provider)
        restored_ms = (perf_counter() - started) * 1000
        with TestClient(
            create_app(target, engine=target_engine, provider=runtime.provider)
        ) as client:

            def request(method, path, body=None):
                return client.request(
                    method,
                    path,
                    json=body,
                    headers={"X-Dev-Subject": "fixture-admin", "Idempotency-Key": str(uuid4())},
                )

            assert request("GET", "/api/v1/me").status_code == 200
            assert_originals(request, corpus)
        assert runtime.request("GET", "/api/v1/me").status_code == 503
        return {
            "algorithm": old_manifest["encryption"]["algorithm"],
            "old_key_after_rotation": "verified",
            "restored_originals_sha256_verified": corpus["count"],
            "source_closed_after_open": True,
            "backup_ms": round(backup_ms, 3),
            "restore_verify_open_ms": round(restored_ms, 3),
            "production_rpo_rto": "not_fixed",
        }
    finally:
        if target_engine:
            target_engine.dispose()
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA IF EXISTS "{schema}_business" CASCADE'))
            db.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def save_report(folder, report):
    value = {
        **report,
        "source_manifest_sha256": source_manifest()[1],
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "scope": (
            "real project Markdown and verbatim API contract text, controlled identity/scanning, "
            "local baseline; formal targets not frozen"
        ),
    }
    (folder / "report.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
