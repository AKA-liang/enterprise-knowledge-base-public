from uuid import uuid4

import pytest
from domain_fixtures import add_version, join_unit, new_unit, seed_document, subject
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.errors import ApiError
from app.restart.context import assert_context, current_context
from app.restart.documents import check_processing_policy, consume_review_notice
from app.restart.models import (
    AuditEvent,
    Document,
    DocumentGrant,
    DocumentVersion,
    Installation,
    Operation,
    OutboxEvent,
    ProcessingPolicy,
    RedactedDocumentLink,
    ReviewNotice,
    ScanReceipt,
    VersionCandidate,
    VersionSafetyState,
    now,
)

pytestmark = pytest.mark.acceptance(
    "INV01", "INV03", "INV04", "AUTH02", "AUTH04", "AUTH05", "WF11", "RD01", "RD03"
)


def get(runtime, doc, account=None, suffix=""):
    return runtime.request(
        "GET",
        f"/api/v1/documents/{doc['id']}{suffix}",
        subject=subject(runtime, account) if account else "fixture-admin",
    )


def roles(runtime, account, items):
    response = runtime.request(
        "PUT",
        f"/api/v1/admin/accounts/{account['id']}/role-assignments",
        {"assignments": items},
        revision=account["revision"],
    )
    assert response.status_code == 200, response.text
    return response.json()["resource"]


def company_admin(runtime, account):
    return roles(
        runtime,
        account,
        [{"role": "company_knowledge_admin", "scope_kind": "company", "scope_id": None}],
    )


def test_system_admin_has_no_private_title_or_document_rights(runtime, create_account):
    owner = create_account()
    doc = seed_document(runtime, owner["id"])
    assert get(runtime, doc).status_code == 404
    assert runtime.request("GET", "/api/v1/documents").json()["items"] == []
    assert get(runtime, doc, owner).json()["title"] == "有效标题"
    response = runtime.request(
        "PATCH",
        f"/api/v1/documents/{doc['id']}/processing-policy",
        {"external_processing_forbidden": True},
        revision=1,
    )
    assert response.status_code == 404


def test_direct_department_union_does_not_inherit_parent(
    runtime, create_account, create_department
):
    owner, reader = create_account("owner"), create_account("reader")
    parent = create_department("上级")
    child = create_department("下级", parent["id"])
    other = create_department("其他部门")
    doc = seed_document(
        runtime, owner["id"], scopes=[("department", parent["id"]), ("department", other["id"])]
    )

    def set_depts(ids, revision):
        return runtime.request(
            "PUT",
            f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
            {"department_ids": ids},
            revision=revision,
        ).json()["resource"]

    reader = set_depts([child["id"]], reader["revision"])
    assert get(runtime, doc, reader).status_code == 404
    reader = set_depts([child["id"], other["id"]], reader["revision"])
    assert get(runtime, doc, reader).status_code == 200
    runtime.request(
        "POST",
        f"/api/v1/admin/departments/{other['id']}/status-events",
        {"action": "deactivate"},
        revision=1,
    )
    assert get(runtime, doc, reader).status_code == 404


def test_customer_account_unit_union_uses_current_conditions(runtime, create_account):
    owner, customer = create_account("owner"), create_account("customer", "customer")
    unit = new_unit(runtime)
    join_unit(runtime, customer, unit)
    doc = seed_document(
        runtime,
        owner["id"],
        scopes=[("customer_unit", unit["id"]), ("customer_account", customer["id"])],
    )
    assert get(runtime, doc, customer).status_code == 200
    runtime.request(
        "PATCH", f"/api/v1/admin/customer-units/{unit['id']}", {"status": "inactive"}, revision=1
    )
    assert get(runtime, doc, customer).status_code == 200
    with runtime.factory.begin() as db:
        grant = db.scalar(
            select(DocumentGrant).where(
                DocumentGrant.document_id == doc["id"],
                DocumentGrant.target_kind == "customer_account",
            )
        )
        grant.state = "revoked"
        db.get(Installation, 1).revision += 1
    assert get(runtime, doc, customer).status_code == 404
    runtime.request(
        "PATCH", f"/api/v1/admin/customer-units/{unit['id']}", {"status": "active"}, revision=2
    )
    assert get(runtime, doc, customer).status_code == 200
    join_unit(runtime, customer, new_unit(runtime, "新单位"))
    assert get(runtime, doc, customer).status_code == 404


def test_candidate_title_isolated_and_maintainer_not_all_history(runtime, create_account):
    owner, maintainer, reader = (
        create_account("owner"),
        create_account("maintainer"),
        create_account("reader"),
    )
    doc = seed_document(
        runtime, owner["id"], maintainer=maintainer["id"], scopes=[("company", None)]
    )
    with runtime.factory.begin() as db:
        row = db.get(Document, doc["id"])
        historical = add_version(db, row, owner["id"], 2, "历史标题")
        candidate = add_version(db, row, maintainer["id"], 3, "绝密待审标题")
        db.add(
            VersionCandidate(
                document_id=row.id,
                version_id=candidate.id,
                submitted_by=maintainer["id"],
                origin="manual",
                state="pending_review",
            )
        )
        old_id, candidate_id = historical.id, candidate.id
    assert get(runtime, doc, reader).json()["title"] == "有效标题"
    assert "绝密待审标题" not in get(runtime, doc, reader).text
    assert get(runtime, doc, reader, "/versions").status_code == 403
    visible = get(runtime, doc, maintainer, "/versions").json()["items"]
    assert {r["id"] for r in visible} == {doc["version_id"], candidate_id}
    uploader_versions = get(runtime, doc, owner, "/versions").json()["items"]
    assert {r["id"] for r in uploader_versions} == {doc["version_id"], old_id}


def test_effective_version_must_belong_to_document(runtime, create_account):
    owner = create_account()
    one, two = seed_document(runtime, owner["id"]), seed_document(runtime, owner["id"])
    with runtime.factory() as db, pytest.raises(IntegrityError):
        db.execute(
            update(Document)
            .where(Document.id == one["id"])
            .values(current_version_id=two["version_id"], current_generation_id=None)
        )
        db.commit()


def test_immutable_originals_and_shared_fact_guard(runtime, create_account):
    owner = create_account()
    doc = seed_document(runtime, owner["id"], scopes=[("company", None)])
    for model, values in [
        (DocumentVersion, {"display_title": "overwrite"}),
        (Document, {"first_shared_at": None}),
        (Document, {"original_uploader_id": runtime.admin_id}),
    ]:
        with runtime.factory() as db, pytest.raises(DBAPIError, match="[Ii]mmutable"):
            db.execute(
                update(model)
                .where(model.id == (doc["version_id"] if model is DocumentVersion else doc["id"]))
                .values(**values)
            )
            db.commit()


def test_public_only_valid_current_safe_metadata(runtime, create_account):
    owner = create_account()
    public = seed_document(runtime, owner["id"], scopes=[("public", None)])
    private = seed_document(runtime, owner["id"])
    runtime.client.post("/api/v1/public/sessions")
    path = f"/api/v1/public/documents/{public['id']}"
    response = runtime.client.get(path)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"id", "title", "current_version_id", "media_type"}
    assert runtime.client.get(f"/api/v1/public/documents/{private['id']}").status_code == 404
    with runtime.factory.begin() as db:
        db.get(VersionSafetyState, public["version_id"]).state = "isolated"
    assert runtime.client.get(path).status_code == 404
    assert runtime.client.get(f"/api/v1/content/{uuid4()}").status_code == 404
    assert (
        runtime.client.post(
            "/api/v1/document-content-grants", json={"document_id": public["id"]}
        ).status_code
        == 401
    )


def test_scan_receipt_identity_and_revocation_gate(runtime, create_account):
    owner = create_account()
    doc = seed_document(runtime, owner["id"], scopes=[("public", None)])
    runtime.client.post("/api/v1/public/sessions")
    path = f"/api/v1/public/documents/{doc['id']}"
    with runtime.factory.begin() as db:
        state = db.get(VersionSafetyState, doc["version_id"])
        db.get(ScanReceipt, state.effective_receipt_id).sha256 = "0" * 64
    assert runtime.client.get(path).status_code == 404
    with runtime.factory.begin() as db:
        receipt = db.scalar(select(ScanReceipt))
        receipt.sha256, receipt.revoked_at = "f" * 64, now()
    assert runtime.client.get(path).status_code == 404


def test_maintenance_assignment_preserves_uploader_and_grants(runtime, create_account):
    owner, next_owner = create_account("owner"), create_account("next")
    admin = company_admin(runtime, create_account("knowledge"))
    doc = seed_document(runtime, owner["id"], scopes=[("company", None)])
    path = f"/api/v1/documents/{doc['id']}/maintenance-assignments"
    payload = {"new_maintainer_user_id": next_owner["id"]}
    assert (
        runtime.request(
            "POST", path, payload, revision=1, subject=subject(runtime, owner)
        ).status_code
        == 403
    )
    response = runtime.request("POST", path, payload, revision=1, subject=subject(runtime, admin))
    assert response.status_code == 200, response.text
    assert response.json()["resource"]["original_uploader_id"] == owner["id"]
    assert response.json()["resource"]["maintainer_id"] == next_owner["id"]
    assert "history" not in get(runtime, doc, next_owner).json()["allowed_actions"]


def test_policy_personal_department_and_zero_scopes(runtime, create_account, create_department):
    owner, knowledge = create_account("owner"), create_account("knowledge")
    company = company_admin(runtime, create_account("company-admin"))
    dept = create_department()
    knowledge = roles(
        runtime,
        knowledge,
        [
            {
                "role": "department_knowledge_admin",
                "scope_kind": "department",
                "scope_id": dept["id"],
            }
        ],
    )
    personal = seed_document(runtime, owner["id"])
    shared = seed_document(runtime, owner["id"], scopes=[("department", dept["id"])])

    def patch(doc, account, revision=1):
        return runtime.request(
            "PATCH",
            f"/api/v1/documents/{doc['id']}/processing-policy",
            {"external_processing_forbidden": True},
            revision=revision,
            subject=subject(runtime, account),
        )

    assert patch(personal, owner).status_code == 200
    assert patch(personal, company).status_code == 404
    assert patch(shared, knowledge).status_code == 200
    assert patch(shared, owner, 2).status_code == 403
    with runtime.factory.begin() as db:
        db.execute(
            update(DocumentGrant)
            .where(DocumentGrant.document_id == shared["id"])
            .values(state="revoked")
        )
        db.get(Installation, 1).revision += 1
    assert patch(shared, knowledge, 2).status_code == 404
    assert patch(shared, company, 2).status_code == 200
    with runtime.factory() as db:
        assert db.get(Document, shared["id"]).first_shared_at is not None
        policy = db.get(ProcessingPolicy, shared["id"])
        context = current_context(db, company["id"], str(uuid4()))
        with pytest.raises(ApiError) as caught:
            check_processing_policy(db, runtime.settings, context, shared["id"], policy.revision)
        assert caught.value.code == "EXTERNAL_PROCESSING_FORBIDDEN"


def test_context_and_cursor_reject_changed_membership(runtime, create_account, create_department):
    account = create_account()
    dept = create_department()
    with runtime.factory() as db:
        before = current_context(db, account["id"], str(uuid4()))
        response = runtime.request(
            "PUT",
            f"/api/v1/admin/accounts/{account['id']}/department-memberships",
            {"department_ids": [dept["id"]]},
            revision=account["revision"],
        )
        assert response.status_code == 200
        for check_revision in (True, False):
            with pytest.raises(ApiError) as caught:
                assert_context(db, before, check_revision=check_revision)
            assert caught.value.code == "ACCESS_CONTEXT_CHANGED"
    for _ in range(2):
        seed_document(runtime, account["id"])
    cursor = runtime.request(
        "GET", "/api/v1/documents?limit=1", subject=subject(runtime, account)
    ).json()["next_cursor"]
    assert cursor
    seed_document(runtime, account["id"])
    assert (
        runtime.request(
            "GET", f"/api/v1/documents?limit=1&cursor={cursor}", subject=subject(runtime, account)
        ).status_code
        == 409
    )


def test_redacted_notice_only_effective_events_no_source_right(runtime, create_account):
    owner, replacement = create_account("owner"), create_account("replacement")
    source_doc, target_doc = (
        seed_document(runtime, owner["id"]),
        seed_document(runtime, owner["id"]),
    )
    response = runtime.request(
        "POST",
        f"/api/v1/documents/{source_doc['id']}/redacted-links",
        {"redacted_document_id": target_doc["id"], "basis_version_id": source_doc["version_id"]},
        revision=1,
        subject=subject(runtime, owner),
    )
    assert response.status_code == 200, response.text
    with runtime.factory.begin() as db:
        db.get(Document, target_doc["id"]).maintainer_id = replacement["id"]
        op = Operation(
            actor_key=owner["id"],
            actor_user_id=owner["id"],
            method="POST",
            resource_ref="fixture-effective-mutation",
            key=str(uuid4()),
            command_hash="f" * 64,
            action="document.version_activated",
            request_id=str(uuid4()),
        )
        db.add(op)
        db.flush()
        events = []
        for revision, kind in [
            (1, "document.candidate_ready.applied"),
            (2, "document.version_activated.applied"),
        ]:
            event = OutboxEvent(
                aggregate_kind="document",
                aggregate_id=source_doc["id"],
                aggregate_revision=revision,
                event_type=kind,
                operation_id=op.id,
                payload={},
            )
            db.add(event)
            db.flush()
            events.append(event.id)
    with runtime.factory.begin() as db:
        for eid in events:
            consume_review_notice(db, eid)
        consume_review_notice(db, events[1])
    with runtime.factory() as db:
        assert len(list(db.scalars(select(ReviewNotice)))) == 1
        assert len(list(db.scalars(select(RedactedDocumentLink)))) == 1
    response = get(runtime, target_doc, replacement, "/review-notices")
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["source_document_id"] is None
    assert get(runtime, source_doc, replacement).status_code == 404


def test_unlisted_blocks_ordinary_read_but_keeps_authorized_trace(runtime, create_account):
    owner, reader = create_account("owner"), create_account("reader")
    doc = seed_document(runtime, owner["id"], scopes=[("company", None), ("public", None)])
    assert get(runtime, doc, reader).status_code == 200
    with runtime.factory.begin() as db:
        db.get(Document, doc["id"]).lifecycle = "unlisted"
        db.get(Installation, 1).revision += 1
    assert get(runtime, doc, reader).status_code == 404
    assert get(runtime, doc, owner, "/versions").status_code == 200
    runtime.client.post("/api/v1/public/sessions")
    assert runtime.client.get(f"/api/v1/public/documents/{doc['id']}").status_code == 404


def test_document_reads_have_no_body_audit_and_random_visitor_subject(runtime, create_account):
    owner = create_account()
    doc = seed_document(runtime, owner["id"], scopes=[("public", None)])
    assert get(runtime, doc, owner).status_code == 200
    visitor = runtime.client.post("/api/v1/public/sessions").json()
    assert runtime.client.get(f"/api/v1/public/documents/{doc['id']}").status_code == 200
    with runtime.factory() as db:
        events = list(db.scalars(select(AuditEvent).where(AuditEvent.target_id == doc["id"])))
        assert {row.action for row in events} == {
            "document.metadata_read",
            "document.public_metadata_read",
        }
        public = next(row for row in events if row.actor_kind == "visitor")
        assert public.actor_user_id is None and public.visitor_session_id == visitor["session_id"]
        assert all("有效标题" not in str(row.__dict__) for row in events)


def test_policy_replay_rechecks_current_authority(runtime, create_account):
    owner = create_account()
    admin = company_admin(runtime, create_account("knowledge"))
    doc = seed_document(runtime, owner["id"], scopes=[("company", None)])
    path = f"/api/v1/documents/{doc['id']}/processing-policy"
    key = str(uuid4())
    payload = {"external_processing_forbidden": True}
    assert (
        runtime.request(
            "PATCH", path, payload, key=key, revision=1, subject=subject(runtime, admin)
        ).status_code
        == 200
    )
    roles(runtime, admin, [])
    assert (
        runtime.request(
            "PATCH", path, payload, key=key, revision=1, subject=subject(runtime, admin)
        ).status_code
        == 403
    )


def test_client_cannot_rewrite_document_metadata_or_policy_authority(runtime, create_account):
    owner = create_account()
    doc = seed_document(runtime, owner["id"])
    assert (
        runtime.request(
            "PATCH",
            f"/api/v1/documents/{doc['id']}",
            {"title": "未审标题"},
            subject=subject(runtime, owner),
        ).status_code
        == 405
    )
    denied = runtime.request(
        "PATCH",
        f"/api/v1/documents/{doc['id']}/processing-policy",
        {
            "external_processing_forbidden": False,
            "user_id": runtime.admin_id,
            "role": "system_admin",
        },
        revision=1,
        subject=subject(runtime, owner),
    )
    assert denied.status_code == 400 and "system_admin" not in denied.text
