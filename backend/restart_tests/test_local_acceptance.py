import os
from time import perf_counter

import pytest
from local_acceptance import (
    ROOT,
    answer_citations,
    assert_originals,
    assert_private_boundaries,
    latency,
    measure_quality,
    measure_search,
    parsed_lines,
    recovery_drill,
    report_directory,
    save_report,
    verify_project_citation,
)
from project_corpus import import_personal_documents

pytestmark = pytest.mark.acceptance("FMT01", "QA02", "B01", "B02", "R01", "R02", "BOOT02")


def test_latency_statistics_use_real_observations_and_nearest_rank():
    assert latency([10, 40, 20, 30]) == {
        "n": 4,
        "p50_ms": 20,
        "p95_ms": 40,
        "max_ms": 40,
        "method": "nearest_rank",
    }


@pytest.mark.parametrize("values", [[], [-1], [float("nan")], [float("inf")]])
def test_missing_or_invalid_timing_is_never_a_zero_latency_pass(values):
    with pytest.raises(ValueError):
        latency(values)


def test_encrypted_recovery_drill_preserves_private_originals_in_postgresql(
    postgres_runtime, tmp_path
):
    from test_project_corpus import repository

    root = repository(tmp_path / "project")
    corpus = import_personal_documents(postgres_runtime, root, tmp_path / "snapshot")
    result = recovery_drill(postgres_runtime, corpus, tmp_path)
    assert result["algorithm"] == "AES-256-GCM"
    assert result["restored_originals_sha256_verified"] == 2
    assert result["source_closed_after_open"]


def test_quality_verifies_actual_citation_preview_envelope_and_original_value(runtime, tmp_path):
    from knowledge_fixtures import GroundedModel, ask
    from test_project_corpus import repository

    from app.restart.chat_worker import run_one

    r = runtime
    root = repository(tmp_path / "project")
    corpus = import_personal_documents(r, root, tmp_path / "snapshot")
    item = next(i for i in corpus["items"] if i["path"] == "README.md")
    created = ask(r, {"id": r.admin_id}, item["document_id"], question="P027")
    assert created.status_code == 202
    assert run_one(r.factory, r.settings, adapter=GroundedModel())
    result = r.request("GET", f"/api/v1/knowledge/chat-runs/{created.json()['run_id']}").json()
    assert result["status"] == "completed" and result["citations"]
    cited = verify_project_citation(r, result["citations"][0], item, tmp_path / "snapshot", "P027")
    assert cited["expected_value_supported"] and cited["anchor"]["line_start"] == 2
    unrelated = verify_project_citation(
        r, result["citations"][0], item, tmp_path / "snapshot", "UNRECORDED-915"
    )
    assert not unrelated["expected_value_supported"]
    from uuid import uuid4

    unused = {**result["citations"][0], "citation_id": str(uuid4())}
    assert answer_citations(
        {**result, "citations": [*result["citations"], unused]}
    ) == answer_citations(result)
    with pytest.raises(AssertionError):
        answer_citations({**result, "segments": [{"source_refs": [unused["citation_id"]]}]})


@pytest.mark.parametrize(
    "target", ["personal", "no_schema", "wrong_database", "remote", "extra_options"]
)
def test_recovery_drill_refuses_non_disposable_sources_before_any_write(
    target, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from uuid import uuid4

    import local_acceptance
    from pydantic import SecretStr
    from sqlalchemy.engine import make_url

    url = make_url("postgresql+psycopg://fixture:fixture@127.0.0.1/rag_restart_test")
    options = "-csearch_path=restart_test_" + uuid4().hex
    if target == "personal":
        options = "-csearch_path=restart_personal_" + uuid4().hex
    elif target == "no_schema":
        options = ""
    elif target == "wrong_database":
        url = url.set(database="rag_restart_main")
    elif target == "remote":
        url = url.set(host="external.invalid")
    elif target == "extra_options":
        options += " -cother_setting=value"
    url = url.update_query_dict({"options": options})
    r = SimpleNamespace(
        settings=SimpleNamespace(database_url=SecretStr(url.render_as_string(hide_password=False)))
    )
    monkeypatch.setattr(
        local_acceptance,
        "create_engine",
        lambda *_a, **_k: pytest.fail("No connection is allowed."),
    )
    with pytest.raises(ValueError):
        recovery_drill(r, {}, tmp_path / "unused")
    assert not (tmp_path / "unused").exists()


@pytest.mark.skipif(
    os.environ.get("RESTART_RUN_PROJECT_ACCEPTANCE") != "1",
    reason="Explicit real project/model acceptance is required.",
)
def test_real_project_docs_private_quality_search_and_encrypted_recovery(
    postgres_runtime, tmp_path
):
    r = postgres_runtime
    folder = report_directory()
    report = {"status": "running", "transport": "in_process_http", "model_budget": "not_fixed"}
    try:
        started = perf_counter()
        corpus = import_personal_documents(r, ROOT, tmp_path / "project-documents")
        report["corpus"] = {
            "kind": corpus["corpus_kind"],
            "files": corpus["count"],
            "bytes": sum(item["bytes"] for item in corpus["items"]),
            "visibility": corpus["visibility"],
            "manifest": corpus["items"],
            "ingest_ms": round((perf_counter() - started) * 1000, 3),
        }
        save_report(folder, report)
        report["exact_nonempty_source_lines"] = parsed_lines(
            r, corpus, tmp_path / "project-documents"
        )
        assert_originals(r.request, corpus)
        report["originals_sha256_verified"] = corpus["count"]
        save_report(folder, report)
        report["private_boundaries"] = assert_private_boundaries(r, corpus)
        save_report(folder, report)
        measure_quality(r, corpus, tmp_path / "project-documents", folder, report)
        report["search_load"] = measure_search(r)
        save_report(folder, report)
        report["recovery"] = recovery_drill(r, corpus, folder)
        report["status"] = "baseline_completed"
    except Exception as exc:
        report["status"] = "failed"
        report["safe_error"] = getattr(exc, "code", type(exc).__name__)
        raise
    finally:
        save_report(folder, report)
