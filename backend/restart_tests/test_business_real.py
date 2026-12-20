"""Actual local HTTP source, PostgreSQL, native parser and configured model loop."""

import hashlib
import json
import os
from pathlib import Path

import pytest
from business_fixtures import TOKEN, document_event, drain, event, fields, grants, provision
from domain_fixtures import subject
from knowledge_fixtures import ask
from sqlalchemy import select
from test_approvals import decide, submit
from test_domain_postgres import creator
from test_knowledge import read_run
from test_source_poller import running_feed

from app.restart import chat_worker
from app.restart.chat_model import ChatModel
from app.restart.config import RestartSettings
from app.restart.source_models import BusinessObject, SourceSyncRun
from app.restart.source_poller import poll_once

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("RESTART_RUN_REAL_COMPONENTS") != "1",
        reason="Explicitly enable real configured model calls.",
    ),
    pytest.mark.acceptance(
        "SRC01", "SRC03", "SRC04", "SRC06", "BIZ01", "BIZ02", "BIZ03", "QA01", "QA02", "QA03"
    ),
]


def test_real_model_and_http_test_source_authorization_citation_loop(postgres_runtime):
    r = postgres_runtime
    settings = RestartSettings()
    for name in ("chat_base_url", "chat_model", "chat_api_key"):
        setattr(r.settings, name, getattr(settings, name))
    connection = provision(r)
    reader, customer = (
        creator(r)("real-business-reader"),
        creator(r)("real-business-customer", kind="customer"),
    )

    class ObservedModel(ChatModel):
        def __init__(self, settings):
            super().__init__(settings)
            self.choices, self.sent_field_sets = [], []

        def select_sources(self, question):
            value = super().select_sources(question)
            self.choices.append(value)
            return value

        def answer(self, question, evidence):
            self.sent_field_sets.append(
                [e.get("field_codes", []) for e in evidence if e.get("record_snapshot_id")]
            )
            return super().answer(question, evidence)

    model, observations = ObservedModel(r.settings), []
    with running_feed() as (peer, url):
        peer["pages"][""] = {
            "events": [event(connection), document_event(connection)],
            "next_cursor": "stable",
            "has_more": False,
        }

        def poll():
            return poll_once(
                r.factory,
                r.settings,
                connection_id=connection,
                feed_url=url,
                event_token=TOKEN,
                feed_token="synthetic-feed-token",
            )

        assert poll()["succeeded"]
        drain(r)
        with r.factory() as db:
            obj = db.scalar(select(BusinessObject))
            object_id = obj.id
            source_doc = db.scalar(
                select(SourceSyncRun).where(SourceSyncRun.candidate_id.is_not(None))
            )
            doc_id, doc_version = source_doc.identity_id, source_doc.version_id
            from app.restart.source_models import SourceIdentity

            doc_id = db.get(SourceIdentity, doc_id).document_id
        grants(
            r,
            object_id,
            [
                {"kind": "employee", "id": reader["id"]},
                {"kind": "customer_account", "id": customer["id"]},
            ],
        )
        fields(r, ["name", "owner", "progress", "source_name", "source_version"])
        admin = {"id": r.admin_id}
        req = submit(r, admin, {"id": doc_id, "version_id": doc_version}, [{"kind": "company"}])
        assert decide(r, admin, req).status_code == 200
        questions = [
            (
                reader,
                "auto",
                "请查询项目台账：青松项目当前负责人和进度原值分别是什么？",
                {"business"},
                "林晓",
            ),
            (reader, "documents", "青松项目制度规定的项目例会在周几？", {"document"}, "周一"),
            (reader, "business", "青松项目当前负责人是谁？请引用原始记录。", {"business"}, "林晓"),
            (
                reader,
                "auto",
                "请同时依据项目制度文档和项目台账，给出青松项目的例会日期及当前负责人。",
                {"document", "business"},
                "林晓",
            ),
            (
                reader,
                "auto",
                "青松项目的例会在周几？负责人和登记进度是多少？",
                {"document", "business"},
                "林晓",
            ),
            (customer, "business", "青松项目当前负责人和进度原值是什么？", {"business"}, "林晓"),
        ]
        customer_run = None
        for actor, scope, question, kinds, expected in questions:
            created = ask(r, actor, scope=scope, question=question)
            assert created.status_code == 202, created.text
            assert chat_worker.run_one(r.factory, r.settings, adapter=model)
            result = read_run(r, actor, created.json())
            text = "\n".join(s["text"] or "" for s in result["segments"])
            assert result["status"] == "completed" and expected in text, result
            if scope == "auto" and kinds == {"business"}:
                assert "42" in text, result
            if kinds == {"document", "business"}:
                assert "周一" in text or "星期一" in text, result
                if "登记进度" in question:
                    assert "42" in text, result
            assert {c["source_kind"] for c in result["citations"]} == kinds
            for citation in result["citations"]:
                current = r.request(
                    "GET",
                    f"/api/v1/knowledge/citations/{citation['citation_id']}",
                    subject=subject(r, actor),
                )
                assert current.status_code == 200 and current.json()["visibility"] == "visible"
            if actor is customer:
                assert "INTERNAL" not in json.dumps(result) and "private_note" not in set().union(
                    *(set(f) for f in model.sent_field_sets[-1])
                )
                customer_run = result
            observations.append(
                {
                    "scope": scope,
                    "actor_kind": "customer" if actor is customer else "employee",
                    "status": result["status"],
                    "source_kinds": sorted(kinds),
                    "expected_value_present": expected in text,
                    "answer_sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
        assert model.choices == ["business", "both", "both"]
        # Re-reading a real answer after a field cancellation cannot recover the
        # previously generated value via summary, citation, copy or old reference.
        fields(r, ["name"])
        hidden = read_run(r, customer, customer_run)
        assert all(s["text"] is None for s in hidden["segments"])
        peer["available"] = False
        assert not poll()["succeeded"]
        stale = r.request("POST", "/api/v1/business/record-queries", {}, subject=subject(r, reader))
        assert stale.json()["items"][0]["sync_error"] == "SOURCE_UNREACHABLE"
        grants(r, object_id, [])
        assert (
            r.request(
                "POST", "/api/v1/business/record-queries", {}, subject=subject(r, reader)
            ).json()["items"]
            == []
        )
        peer["available"] = True
        assert poll()["succeeded"]
        assert (
            r.request(
                "POST", "/api/v1/business/record-queries", {}, subject=subject(r, reader)
            ).json()["items"]
            == []
        )
    output = (
        Path(
            os.environ.get(
                "RESTART_COMPONENT_REPORT_DIR",
                Path(__file__).resolve().parents[2] / "tmp/restart-verification/d",
            )
        )
        / "real-model-source-loop.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "database": "actual PostgreSQL",
                "source": "actual loopback HTTP synthetic feed",
                "model": settings.chat_model,
                "source_choices": model.choices,
                "questions": observations,
                "customer_field_revocation": "passed",
                "disconnect_last_success": "passed",
                "retry_did_not_restore_revoked_grants": "passed",
                "identity": "controlled",
                "scanner": "controlled",
                "deployed": False,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
