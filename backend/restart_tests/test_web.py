import json
from uuid import uuid4

import pytest
from domain_fixtures import subject
from knowledge_fixtures import GroundedModel, ask, upload
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_domain_postgres import creator
from test_file_intake import ControlledScanner
from web_fixtures import configure_web, web_source

from app.restart.chat_worker import run_one as chat_one
from app.restart.file_worker import run_one as file_one
from app.restart.models import AuditEvent, Document, DocumentGrant, DocumentVersion
from app.restart.web import provenance
from app.restart.web_models import WebCapture, WebResult

pytestmark = pytest.mark.acceptance("EXT01", "EXT02", "EXT03", "API04")


@pytest.fixture(params=["runtime", "postgres_runtime"])
def eruntime(request):
    return request.getfixturevalue(request.param)


def search(r, owner, question="青松网络指引", *, key=None, **extra):
    response = r.request(
        "POST",
        "/api/v1/knowledge/web-searches",
        {"question": question, **extra},
        key=key,
        subject=subject(r, owner),
    )
    assert response.status_code == 201, response.text
    return response.json()


def save(r, owner, result, *, key=None, **extra):
    return r.request(
        "POST",
        f"/api/v1/knowledge/web-results/{result}/captures",
        {"retention_confirmed": True, "initial_processing_policy": False, **extra},
        key=key,
        subject=subject(r, owner),
    )


def test_web_opt_in_exact_query_and_network_citation(eruntime):
    r = eruntime
    owner = creator(r)()
    upload(r, owner, "青松内部唯一标记 INTERNAL-SECRET-783。".encode())
    with web_source() as source:
        configure_web(r, source)
        plain = ask(r, owner, question="青松", scope="documents").json()
        assert chat_one(r.factory, r.settings, adapter=GroundedModel())
        assert source.requests == []
        chosen = ask(
            r,
            owner,
            question="青松网络指引",
            scope="documents",
            web={"enabled": True, "keywords": ["青松", "网络指引"]},
        )
        assert chosen.status_code == 202, chosen.text
        model = GroundedModel()
        assert chat_one(r.factory, r.settings, adapter=model)
        sent = source.requests[0]
        assert sent["body"] == {"query": "青松 网络指引", "count": 5, "need_content": False}
        assert "INTERNAL-SECRET-783" not in json.dumps(sent)
        assert not any(h.lower() in {"cookie", "x-dev-subject"} for h in sent["headers"])
        result = r.request(
            "GET",
            f"/api/v1/knowledge/chat-runs/{chosen.json()['run_id']}",
            subject=subject(r, owner),
        ).json()
        assert result["status"] == "completed", result
        assert {c["source_kind"] for c in result["citations"]} == {"document", "web"}
        web = next(c for c in result["citations"] if c["source_kind"] == "web")
        assert web["web_result"]["url"] == source.url
        assert web["web_result"]["retrieved_at"]
        read = r.request(
            "GET", f"/api/v1/knowledge/citations/{web['citation_id']}", subject=subject(r, owner)
        )
        assert read.status_code == 200
        assert read.json()["source_kind"] == "web"
        assert plain["run_id"] != result["run_id"]


def test_web_search_save_complete_body_private_scan_and_independent_copy(eruntime):
    r = eruntime
    owner, other = creator(r)("owner"), creator(r)("other")
    with web_source() as source:
        configure_web(r, source)
        key = str(uuid4())
        found = search(r, owner, key=key)
        assert search(r, owner, key=key) == found
        assert len(source.requests) == 1
        identity = found["results"][0]["id"]
        key = str(uuid4())
        receipt = save(r, owner, identity, key=key)
        assert receipt.status_code == 201, receipt.text
        saved = receipt.json()
        assert saved["status"] == "intake_pending", saved
        assert save(r, owner, identity, key=key).json() == saved
        assert len(source.requests) == 2
        assert (
            r.request(
                "GET", f"/api/v1/knowledge/web-searches/{found['id']}", subject=subject(r, owner)
            ).status_code
            == 200
        )
        assert (
            r.request(
                "GET", f"/api/v1/knowledge/web-captures/{saved['id']}", subject=subject(r, owner)
            ).status_code
            == 200
        )
        assert file_one(r.factory, r.settings, scanner=ControlledScanner())
        assert file_one(r.factory, r.settings)
        source.status, source.body = 404, "已变更"
        response = r.request(
            "POST", "/api/v1/knowledge/search", {"query": "PAGE-END-017"}, subject=subject(r, owner)
        )
        assert response.status_code == 200, response.text
        hit = response.json()["items"][0]
        assert hit["web_source"]["url"] == source.url
        assert hit["web_source"]["saved_at"]
        assert "PAGE-END-017" in hit["text"]
        foreign = r.request(
            "POST", "/api/v1/knowledge/search", {"query": "PAGE-END-017"}, subject=subject(r, other)
        )
        assert foreign.json()["items"] == []
        assert (
            r.request(
                "GET", f"/api/v1/knowledge/web-captures/{saved['id']}", subject=subject(r, other)
            ).status_code
            == 404
        )
        assert save(r, other, identity).status_code == 404
        with r.factory() as db:
            doc = db.get(Document, saved["document_id"])
            assert doc.origin_kind == "web_saved" and doc.personal_owner_id == owner["id"]
            assert not list(
                db.scalars(select(DocumentGrant).where(DocumentGrant.document_id == doc.id))
            )
            version = db.get(DocumentVersion, doc.current_version_id)
            from app.restart.content import read_verified

            assert b"PAGE-END-017" in read_verified(db, r.settings, version)


@pytest.mark.parametrize("failure", ["incomplete", "forbidden", "unavailable", "bare_fetch"])
def test_web_capture_failures_never_save_snippet(eruntime, failure):
    r = eruntime
    owner = creator(r)()
    with web_source() as source:
        configure_web(r, source)
        found = search(r, owner)
        if failure == "incomplete":
            source.complete = False
        elif failure == "forbidden":
            source.retention = False
        elif failure == "unavailable":
            source.status = 403
        else:
            r.settings.web_provider_mode = "deepseek"
        receipt = save(r, owner, found["results"][0]["id"])
        assert receipt.status_code == 201, receipt.text
        result = receipt.json()
        assert result["status"] == "failed" and result["safe_error"]
        assert result["document_id"] is None and result["candidate_id"] is None
        with r.factory() as db:
            assert db.scalar(select(Document.id)) is None
            assert not db.get(WebCapture, result["id"]).evidence
            assert source.body not in str([e.safe_details for e in db.scalars(select(AuditEvent))])


def test_web_customer_guest_selection_and_limits_are_rejected(eruntime):
    r = eruntime
    owner, customer = creator(r)(), creator(r)("customer", kind="customer")
    with web_source() as source:
        configure_web(r, source)
        found = search(r, owner)
        assert (
            r.request(
                "POST",
                "/api/v1/knowledge/web-searches",
                {"question": "青松"},
                subject=subject(r, customer),
            ).status_code
            == 403
        )
        assert (
            r.request(
                "GET", f"/api/v1/knowledge/web-searches/{found['id']}", subject=subject(r, customer)
            ).status_code
            == 403
        )
        assert save(r, customer, found["results"][0]["id"]).status_code == 403
        assert (
            r.client.post("/api/v1/knowledge/web-searches", json={"question": "青松"}).status_code
            == 401
        )
        assert ask(r, customer, web={"enabled": True}).status_code == 403
        doc = upload(r, owner)
        assert ask(r, owner, doc["document_id"], web={"enabled": True}).status_code == 400
        assert ask(r, owner, question="长" * 129, web={"enabled": True}).status_code == 400
        assert len(source.requests) == 1


def test_web_source_evidence_is_immutable_and_bound_to_the_saved_version(eruntime):
    r = eruntime
    owner = creator(r)()
    with web_source() as source:
        configure_web(r, source)
        found = search(r, owner)
        identity = found["results"][0]["id"]
        saved = save(r, owner, identity).json()
        assert file_one(r.factory, r.settings, scanner=ControlledScanner())
        assert file_one(r.factory, r.settings)
        with r.factory() as db:
            row = db.get(WebResult, identity)
            row.snippet = "伪造后改内容"
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()
            original = db.get(Document, saved["document_id"]).current_version_id
            assert provenance(db, saved["document_id"], original)["url"] == source.url
            assert provenance(db, saved["document_id"], str(uuid4())) is None
