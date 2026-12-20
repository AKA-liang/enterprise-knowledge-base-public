from datetime import timedelta
from uuid import uuid4

import pytest
from domain_fixtures import subject
from knowledge_fixtures import GroundedModel, ask, upload, workbook
from sqlalchemy import func, select
from test_domain_postgres import creator
from test_personal_lifecycle import request_purge

from app.restart import chat_worker
from app.restart.models import (
    AnswerSegment,
    ChatRun,
    Document,
    DocumentGrant,
    IndexGeneration,
    Installation,
    ParsedChunk,
    ProcessingPolicy,
)

pytestmark = pytest.mark.acceptance(
    "QA01", "QA02", "QA03", "QA04", "QA05", "FMT06", "API01", "API04", "INV01", "INV10"
)


@pytest.fixture(params=["runtime", "postgres_runtime"])
def kruntime(request):
    return request.getfixturevalue(request.param)


def search(r, owner, query="青松", **extra):
    return r.request(
        "POST", "/api/v1/knowledge/search", {"query": query, **extra}, subject=subject(r, owner)
    )


def read_run(r, owner, run):
    response = r.request(
        "GET", f"/api/v1/knowledge/chat-runs/{run['run_id']}", subject=subject(r, owner)
    )
    assert response.status_code == 200, response.text
    return response.json()


def share(r, doc_id, kind="company", target=None):
    with r.factory.begin() as db:
        doc = db.get(Document, doc_id)
        from app.restart.models import now

        if doc.first_shared_at is None:
            doc.first_shared_at = now()
        db.add(
            DocumentGrant(
                document_id=doc_id,
                target_kind=kind,
                state="active",
                activation_request_id=str(uuid4()),
                customer_user_id=target if kind == "customer_account" else None,
            )
        )
        db.get(Installation, 1).revision += 1


def test_native_upload_search_selected_answer_source_history_and_replay(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    candidate = upload(r, owner)
    found = search(r, owner)
    assert found.status_code == 200, found.text
    hit = found.json()["items"][0]
    assert hit["version_id"] == candidate["version_id"] and hit["anchor"]["paragraph_start"] == 1
    source = r.request(
        "GET", f"/api/v1/knowledge/chunks/{hit['chunk_id']}", subject=subject(r, owner)
    )
    assert source.status_code == 200 and source.json()["source"]["text"] == hit["text"]
    key = str(uuid4())
    created = ask(r, owner, candidate["document_id"], key=key)
    assert created.status_code == 202, created.text
    with r.factory() as db:
        operation_id = db.get(ChatRun, created.json()["run_id"]).operation_id
    operation = r.request("GET", f"/api/v1/operations/{operation_id}", subject=subject(r, owner))
    assert operation.json()["result_ref"] == {"kind": "chat_run", "id": created.json()["run_id"]}
    model = GroundedModel()
    assert chat_worker.run_one(r.factory, r.settings, adapter=model)
    result = read_run(r, owner, created.json())
    assert result["status"] == "completed" and model.calls == 1
    assert "林晓" in result["segments"][0]["text"]
    assert result["citations"][0]["anchor"]["version_id"] == candidate["version_id"]
    replay = ask(r, owner, candidate["document_id"], key=key)
    assert replay.json()["run_id"] == result["run_id"]
    assert not chat_worker.run_one(r.factory, r.settings, adapter=model)
    history = r.request(
        "GET",
        f"/api/v1/knowledge/conversations/{result['conversation_id']}",
        subject=subject(r, owner),
    )
    assert history.status_code == 200 and len(history.json()["messages"]) == 1
    assert r.request("GET", "/api/v1/knowledge/conversations", subject=subject(r, owner)).json()[
        "items"
    ]
    citation = result["citations"][0]["citation_id"]
    assert (
        r.request(
            "GET", f"/api/v1/knowledge/citations/{citation}", subject=subject(r, owner)
        ).status_code
        == 200
    )
    assert (
        r.request(
            "GET", f"/api/v1/knowledge/chunks/{hit['chunk_id']}/original", subject=subject(r, owner)
        ).status_code
        == 200
    )
    assert (
        r.request(
            "GET", f"/api/v1/knowledge/citations/{citation}/source", subject=subject(r, owner)
        ).status_code
        == 200
    )


def test_private_foreign_selection_history_and_idempotency_are_isolated(kruntime):
    r = kruntime
    create = creator(r)
    owner, outsider = create("owner"), create("outsider")
    c = upload(r, owner)
    assert search(r, outsider).json()["items"] == []
    assert ask(r, outsider, c["document_id"]).status_code == 404
    created = ask(r, owner, c["document_id"]).json()
    assert (
        r.request(
            "GET", f"/api/v1/knowledge/chat-runs/{created['run_id']}", subject=subject(r, outsider)
        ).status_code
        == 404
    )
    assert (
        r.request(
            "GET",
            f"/api/v1/knowledge/conversations/{created['conversation_id']}",
            subject=subject(r, outsider),
        ).status_code
        == 404
    )
    empty = ask(r, owner, selection={"mode": "documents", "document_ids": []})
    assert empty.status_code == 400
    key = str(uuid4())
    assert ask(r, owner, c["document_id"], key=key).status_code == 202
    assert ask(r, owner, c["document_id"], question="changed question", key=key).status_code == 409


def test_failed_new_office_version_keeps_last_effective_search_content(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    current = upload(r, owner)
    # A second private version is allowed only after the first candidate activated.
    with r.factory() as db:
        revision = db.get(Document, current["document_id"]).revision
    from test_file_intake import ControlledScanner, candidate, send_parts

    from app.restart.file_worker import run_one

    broken = bytes.fromhex("d0cf11e0a1b11ae1") + b"invalid00"
    response = r.request(
        "POST",
        "/api/v1/uploads",
        {
            "document_id": current["document_id"],
            "title": "limited",
            "filename": "broken.doc",
            "size": len(broken),
            "declared_format": "doc",
        },
        revision=revision,
        subject=subject(r, owner),
    )
    assert response.status_code == 201, response.text
    send_parts(r, owner, response.json(), broken)
    run_one(r.factory, r.settings, scanner=ControlledScanner())
    run_one(r.factory, r.settings)
    limited = candidate(r, owner, response.json())
    assert limited["processing_state"] == "limited"
    assert {h["version_id"] for h in search(r, owner).json()["items"]} == {current["version_id"]}


def test_uncertain_region_searches_but_never_enters_model_evidence(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    c = upload(r, owner, "可靠区域林晓\n不确定区域噪声".encode())
    with r.factory.begin() as db:
        chunks = list(db.scalars(select(ParsedChunk).order_by(ParsedChunk.ordinal)))
        chunks[1].quality = "uncertain"
        from app.restart.knowledge import CHUNK_FIELDS
        from app.restart.parsing import manifest

        db.get(IndexGeneration, c["generation_id"]).manifest_ref = manifest(
            [{f: getattr(row, f) for f in CHUNK_FIELDS} for row in chunks]
        )
    hits = search(r, owner, "不确定区域", match_mode="keyword").json()["items"]
    assert hits[0]["quality"] == "uncertain"
    created = ask(r, owner, c["document_id"], question="噪声").json()
    model = GroundedModel()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    result = read_run(r, owner, created)
    assert result["status"] == "evidence_insufficient" and model.calls == 0


def test_external_forbidden_mixed_selection_never_sends_allowed_subset(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    a = upload(r, owner)
    b = upload(r, owner, b"unrelated forbidden document")
    with r.factory.begin() as db:
        policy = db.get(ProcessingPolicy, b["document_id"])
        policy.external_processing_forbidden, policy.revision = True, policy.revision + 1
    response = ask(
        r,
        owner,
        selection={"mode": "documents", "document_ids": [a["document_id"], b["document_id"]]},
    )
    assert response.status_code == 403, response.text
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ChatRun)) == 0


@pytest.mark.parametrize("timing", ["before_send", "after_result"])
def test_revocation_blocks_outbound_or_late_result_and_search(kruntime, timing):
    r = kruntime
    create = creator(r)
    owner, reader = create("owner"), create("reader")
    c = upload(r, owner)
    share(r, c["document_id"])
    created = ask(r, reader, c["document_id"]).json()

    def revoke():
        with r.factory.begin() as db:
            db.scalar(select(DocumentGrant)).state = "revoked"
            doc = db.get(Document, c["document_id"])
            doc.authorization_revision += 1
            db.get(Installation, 1).revision += 1

    model = GroundedModel()
    chat_worker.run_one(r.factory, r.settings, adapter=model, **{timing: revoke})
    result = read_run(r, reader, created)
    assert result["status"] == "context_changed" and not result["segments"]
    assert model.calls == (0 if timing == "before_send" else 1)
    assert search(r, reader).json()["items"] == []


def test_history_revocation_hides_mislabelled_copy_and_keeps_safe_summary(kruntime):
    r = kruntime
    create = creator(r)
    owner, reader = create("owner"), create("reader")
    c = upload(r, owner)
    share(r, c["document_id"])
    created = ask(r, reader, c["document_id"]).json()

    class LabelledModel(GroundedModel):
        def answer(self, question, evidence):
            result = super().answer(question, evidence)
            result.segments[0].kind = "summary"
            result.segments.append(
                type(result.segments[0])(
                    kind="summary",
                    text="该材料说明了相关责任安排。",
                    source_refs=[evidence[0]["ref"]],
                )
            )
            return result

    chat_worker.run_one(r.factory, r.settings, adapter=LabelledModel())
    result = read_run(r, reader, created)
    assert result["segments"][0]["kind"] == "excerpt"
    with r.factory.begin() as db:
        db.scalar(select(DocumentGrant)).state = "revoked"
        db.get(Installation, 1).revision += 1
    result = read_run(r, reader, created)
    assert result["segments"][0]["text"] is None
    assert result["segments"][1]["text"] == "该材料说明了相关责任安排。"
    assert result["citations"][0]["visibility"] == "restricted"
    assert result["citations"][0]["title"] is None


def test_purge_clears_parsed_chunks_questions_and_all_associated_answer_segments(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    c = upload(r, owner)
    created = ask(r, owner, c["document_id"]).json()
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    receipt = request_purge(r, owner, c["document_id"])
    assert receipt.status_code == 202
    assert receipt.json()["purge"]["runtime_state"] == "complete"
    result = read_run(r, owner, created)
    assert result["question"] is None and all(s["text"] is None for s in result["segments"])
    assert result["citations"][0]["visibility"] == "cleared"
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ParsedChunk)) == 0
        assert not any(s.body for s in db.scalars(select(AnswerSegment)))
        assert db.scalar(select(ChatRun)).plan == []


def test_unknown_model_attempt_does_not_automatically_reissue_and_audit_is_body_free(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    c = upload(r, owner)
    created = ask(r, owner, c["document_id"]).json()
    identity = chat_worker.claim(r.factory, r.settings)
    with r.factory.begin() as db:
        from app.restart.models import now

        db.get(ChatRun, identity[0]).lease_until = now() - timedelta(seconds=1)
    model = GroundedModel()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert model.calls == 0
    result = read_run(r, owner, created)
    assert result["safe_error"] == "MODEL_RESULT_UNCONFIRMED"
    from app.restart.models import AuditEvent

    with r.factory() as db:
        assert all(
            "青松" not in str(event.safe_details) for event in db.scalars(select(AuditEvent))
        )


def test_search_cursor_scope_and_manifest_tampering_fail_closed(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    r.settings.search_page_size = 1
    upload(r, owner, "青松第一段\n青松第二段".encode())
    found = search(r, owner)
    cursor = found.json()["next_cursor"]
    assert cursor
    assert search(r, owner, cursor=cursor).json()["items"][0]["text"] == "青松第二段"
    assert search(r, owner, "changed", cursor=cursor).status_code == 409
    with r.factory.begin() as db:
        db.scalar(select(ParsedChunk)).body = "tampered"
    assert search(r, owner).status_code == 409


def test_spreadsheet_saved_value_search_and_calculation_rejected_without_model(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    c = upload(r, owner, workbook(), filename="table.xlsx")
    found = search(r, owner, "84", match_mode="keyword")
    hit = found.json()["items"][0]
    assert hit["anchor"]["cell_range"] == "A2:C2"
    assert hit["table_data"]["cells"][2]["formula"] == "=B2*2"
    created = ask(r, owner, c["document_id"], question="42 的合计是多少？").json()
    model = GroundedModel()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert read_run(r, owner, created)["status"] == "unsupported_calculation" and model.calls == 0


def test_customer_and_public_guest_use_only_their_current_grants(kruntime):
    r = kruntime
    create = creator(r)
    owner, customer = create("owner"), create("customer", "customer")
    c = upload(r, owner)
    assert search(r, customer).json()["items"] == []
    share(r, c["document_id"], "customer_account", customer["id"])
    assert search(r, customer).json()["items"]
    assert r.client.post("/api/v1/public/sessions").status_code == 201
    assert r.client.post("/api/v1/knowledge/search", json={"query": "青松"}).json()["items"] == []
    share(r, c["document_id"], "public")
    assert r.client.post("/api/v1/knowledge/search", json={"query": "青松"}).json()["items"]
    guest = r.client.post(
        "/api/v1/knowledge/chat-runs",
        json={"question": "青松负责人？"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert guest.status_code == 202, guest.text
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    assert (
        r.client.get(f"/api/v1/knowledge/chat-runs/{guest.json()['run_id']}").json()["status"]
        == "completed"
    )
    denied = ask(r, customer, web={"enabled": True})
    assert denied.status_code == 403
    assert ask(r, customer, scope="business").status_code == 202


def test_history_paginates_all_conversations_and_scope_conflicts_keep_stable_error(kruntime):
    r = kruntime
    owner = creator(r)("owner")
    from app.restart.models import Conversation

    with r.factory.begin() as db:
        db.add_all([Conversation(actor_key=owner["id"]) for _ in range(105)])
        db.get(Installation, 1).revision += 1
    ids, cursor = [], None
    while True:
        suffix = "?limit=30" + ("&cursor=" + cursor if cursor else "")
        response = r.request(
            "GET", "/api/v1/knowledge/conversations" + suffix, subject=subject(r, owner)
        )
        assert response.status_code == 200, response.text
        page = response.json()
        ids.extend(v["id"] for v in page["items"])
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
        assert cursor
    assert len(ids) == len(set(ids)) == 105
    for scope, web in [("business", False), ("documents", True)]:
        response = ask(r, owner, str(uuid4()), scope=scope, web={"enabled": web})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_QUERY_SCOPE"


def test_public_knowledge_paths_fix_visitor_audience_and_cover_source_routes(kruntime):
    import io

    from PIL import Image, ImageDraw
    from test_file_intake import ControlledScanner, begin_upload, candidate, send_parts

    from app.restart.file_worker import run_one
    from app.restart.parsing import Block, ParseResult

    r = kruntime
    owner = creator(r)("owner")
    private = upload(r, owner)
    image = Image.new("RGB", (400, 120), "white")
    ImageDraw.Draw(image).text((10, 20), "PUBLIC C017", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data = buffer.getvalue()
    made = send_parts(
        r, owner, begin_upload(r, owner, data, filename="public.png", declared_format="png"), data
    )
    run_one(r.factory, r.settings, scanner=ControlledScanner())

    class LocatedProcessor:
        restricted, evidence_kind, profile, version_aware = True, "test", "controlled-located", True

        def process_version(self, data, *, filename, work_root):
            return ParseResult(
                [
                    Block(
                        "青松负责人林晓 PUBLIC C017",
                        {
                            "kind": "image_region",
                            "image_ref": "original:frame:1",
                            "image_width": 400,
                            "image_height": 120,
                            "bbox": [5, 5, 390, 110],
                        },
                    )
                ],
                self.profile,
            )

    run_one(r.factory, r.settings, processor=LocatedProcessor())
    public = candidate(r, owner, made)
    share(r, public["document_id"], "public")
    assert r.client.post("/api/v1/public/sessions").status_code == 201
    base = "/api/v1/public/knowledge"
    credentials = {"X-Dev-Subject": subject(r, owner)}
    page = r.client.post(base + "/search", json={"query": "青松"}, headers=credentials)
    assert page.status_code == 200, page.text
    assert {h["document_id"] for h in page.json()["items"]} == {public["document_id"]}
    denied = r.client.post(
        base + "/chat-runs",
        json={
            "question": "青松",
            "selection": {"mode": "documents", "document_ids": [private["document_id"]]},
        },
        headers={**credentials, "Idempotency-Key": str(uuid4())},
    )
    assert denied.status_code == 404
    chunk_id = page.json()["items"][0]["chunk_id"]
    preview = r.client.get(base + f"/chunks/{chunk_id}", headers=credentials).json()
    assert preview["image_url"].startswith(base)
    assert r.client.get(preview["image_url"], headers=credentials).content.startswith(b"\x89PNG")
    assert r.client.get(preview["original_url"], headers=credentials).content == data
    created = r.client.post(
        base + "/chat-runs",
        json={"question": "青松负责人是谁？"},
        headers={**credentials, "Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 202, created.text
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    result = r.client.get(base + f"/chat-runs/{created.json()['run_id']}", headers=credentials)
    assert result.status_code == 200 and result.json()["status"] == "completed"
    value = result.json()
    assert r.client.get(base + "/conversations", headers=credentials).json()["items"]
    assert (
        r.client.get(
            base + f"/conversations/{value['conversation_id']}", headers=credentials
        ).status_code
        == 200
    )
    citation_id = value["citations"][0]["citation_id"]
    assert r.client.get(base + f"/citations/{citation_id}", headers=credentials).status_code == 200
    preview = r.client.get(base + f"/citations/{citation_id}/source", headers=credentials)
    assert preview.status_code == 200
    assert r.client.get(preview.json()["image_url"], headers=credentials).content.startswith(
        b"\x89PNG"
    )
    assert r.client.get(preview.json()["original_url"], headers=credentials).content == data
    assert (
        r.request(
            "GET", f"/api/v1/knowledge/chat-runs/{value['run_id']}", subject=subject(r, owner)
        ).status_code
        == 404
    )
    assert r.client.post("/api/v1/public/sessions").status_code == 201
    assert (
        r.client.get(base + f"/chat-runs/{value['run_id']}", headers=credentials).status_code == 404
    )
