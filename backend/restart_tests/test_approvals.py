from uuid import uuid4

import pytest
from domain_fixtures import add_version, new_unit, seed_document, subject
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from test_document_permissions import company_admin, roles
from test_domain_postgres import creator
from test_file_intake import accepted, candidate, grant

from app.restart import approvals
from app.restart.file_adapters import ControlledProcessor
from app.restart.file_worker import run_one
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    Document,
    DocumentGrant,
    IndexGeneration,
    Installation,
    ProcessingPolicy,
)

pytestmark = pytest.mark.acceptance(
    "WF01", "WF05", "WF07", "WF08", "WF10", "API02", "T01", "T02", "T03"
)


def department(r, name):
    response = r.request("POST", "/api/v1/admin/departments", {"name": name})
    assert response.status_code == 201, response.text
    return response.json()["resource"]


def setup(r):
    create = creator(r)
    owner, da, db = [create(n) for n in ("owner", "reviewer-a", "reviewer-b")]
    a, b = department(r, "部门 A"), department(r, "部门 B")
    da = roles(
        r,
        da,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    db = roles(
        r,
        db,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": b["id"]}],
    )
    return owner, da, db, a, b


def scope(kind, target_id=None):
    return {"kind": kind, "id": target_id}


def submit(r, actor, doc, targets, *, key=None, expected=201):
    current = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, actor))
    assert current.status_code == 200, current.text
    response = r.request(
        "POST",
        f"/api/v1/documents/{doc['id']}/approval-requests",
        {"action": "open_scope", "version_id": doc["version_id"], "targets": targets},
        subject=subject(r, actor),
        revision=current.json()["revision"],
        key=key,
    )
    assert response.status_code == expected, response.text
    return response.json()["resource"] if expected == 201 else response


def read(r, actor, req):
    response = r.request("GET", f"/api/v1/approval-requests/{req['id']}", subject=subject(r, actor))
    assert response.status_code == 200, response.text
    return response.json()


def decide(
    r,
    actor,
    req,
    kind=None,
    target_id=None,
    *,
    decision="approve",
    key=None,
    revision=None,
    reason=None,
    checked=False,
):
    row = read(r, actor, req)
    ids = [
        t["id"]
        for t in row["targets"]
        if (not kind or t["target"]["kind"] == kind)
        and (target_id is None or t["target"]["id"] == target_id)
    ]
    return r.request(
        "POST",
        f"/api/v1/approval-requests/{row['id']}/decisions",
        {
            "target_item_ids": ids,
            "decision": decision,
            "reason": reason,
            "public_content_checked": checked,
        },
        subject=subject(r, actor),
        revision=revision or row["revision"],
        key=key,
    )


def test_multidepartment_independent_results_and_private_queue(runtime):
    r = runtime
    owner, da, db, a, b = setup(r)
    doc = seed_document(r, owner["id"])
    readers = []
    for i, target in enumerate([a, b]):
        reader = creator(r)(f"reader-{i}")
        response = r.request(
            "PUT",
            f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
            {"department_ids": [target["id"]]},
            revision=reader["revision"],
        )
        assert response.status_code == 200
        readers.append(response.json()["resource"])
    req = submit(r, owner, doc, [scope("department", a["id"]), scope("department", b["id"])])
    for actor, target in [(da, a), (db, b)]:
        queue = r.request(
            "GET", "/api/v1/approval-requests?limit=1", subject=subject(r, actor)
        ).json()
        assert len(queue["items"]) == 1 and len(queue["items"][0]["targets"]) == 1
        assert queue["items"][0]["targets"][0]["target"]["id"] == target["id"]
        assert (
            r.request("GET", "/api/v1/documents", subject=subject(r, actor)).json()["items"] == []
        )
    assert r.request("GET", "/api/v1/approval-requests").json()["items"] == []
    response = decide(r, da, req, "department", a["id"])
    assert response.status_code == 200, response.text
    for i, reader in enumerate(readers):
        response = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, reader))
        assert response.status_code == (200 if i == 0 else 404)
    assert (
        decide(
            r, db, req, "department", b["id"], decision="reject", reason="不适合本部门"
        ).status_code
        == 200
    )
    result = read(r, owner, req)
    assert {t["state"] for t in result["targets"]} == {"applied", "rejected"}
    with r.factory() as session:
        current = session.get(Document, doc["id"])
        assert (
            current.original_uploader_id
            == current.maintainer_id
            == current.personal_owner_id
            == owner["id"]
        )
        assert current.current_version_id == doc["version_id"] and current.first_shared_at
        assert [g.department_id for g in approvals.documents.live_grants(session, doc["id"])] == [
            a["id"]
        ]
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 2


def test_prerequisite_and_company_customer_public_review(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    customer = creator(r)("customer", kind="customer")
    unit = new_unit(r)
    doc = seed_document(r, owner["id"])
    blocked = submit(r, owner, doc, [scope("public")], expected=409)
    assert blocked.json()["error"]["code"] == "DEPARTMENT_PUBLICATION_REQUIRED"
    first = submit(r, owner, doc, [scope("department", a["id"])])
    assert decide(r, da, first).status_code == 200
    req = submit(
        r,
        owner,
        doc,
        [
            scope("company"),
            scope("customer_unit", unit["id"]),
            scope("customer_account", customer["id"]),
            scope("public"),
        ],
    )
    assert decide(r, kc, req, "public").status_code == 400
    for kind in ["company", "customer_unit", "customer_account", "public"]:
        response = decide(r, kc, req, kind, checked=kind == "public")
        assert response.status_code == 200, response.text
    with r.factory() as db:
        assert len(approvals.documents.live_grants(db, doc["id"])) == 5
        decision = db.scalar(
            select(ApprovalDecision)
            .join(ApprovalTarget, ApprovalDecision.target_id == ApprovalTarget.id)
            .where(ApprovalTarget.target_kind == "public")
        )
        assert decision.public_content_checked


def test_self_review_records_three_facts_and_system_role_not_review(runtime):
    r = runtime
    owner, _, _, a, _ = setup(r)
    owner = roles(
        r,
        owner,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"])])
    forbidden = r.request(
        "POST",
        f"/api/v1/approval-requests/{req['id']}/decisions",
        {"target_item_ids": [req["targets"][0]["id"]], "decision": "approve"},
        revision=req["revision"],
    )
    assert forbidden.status_code in {403, 404}
    assert decide(r, owner, req).status_code == 200
    with r.factory() as db:
        facts = set(
            db.scalars(select(AuditEvent.action).where(AuditEvent.actor_user_id == owner["id"]))
        )
        assert {"approval.submit", "approval.decide", "approval.target.applied"} <= facts
        assert db.scalar(select(ApprovalDecision.actor_id)) == owner["id"]
        assert db.get(ApprovalRequest, req["id"]).submitted_by == owner["id"]


def test_withdraw_only_unapplied_and_new_request_keeps_rejection(runtime):
    r = runtime
    owner, da, db, a, b = setup(r)
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"]), scope("department", b["id"])])
    assert decide(r, da, req, "department", a["id"]).status_code == 200
    updated = read(r, owner, req)
    response = r.request(
        "POST",
        f"/api/v1/approval-requests/{req['id']}/withdraw",
        {},
        subject=subject(r, owner),
        revision=updated["revision"],
    )
    assert response.status_code == 200, response.text
    assert {t["state"] for t in response.json()["resource"]["targets"]} == {"applied", "withdrawn"}
    second = submit(r, owner, doc, [scope("department", b["id"])])
    assert decide(r, db, second, decision="reject").status_code == 400
    assert decide(r, db, second, decision="reject", reason="资料需修改").status_code == 200
    third = submit(r, owner, doc, [scope("department", b["id"])])
    assert len({req["id"], second["id"], third["id"]}) == 3
    assert read(r, owner, second)["targets"][0]["decision"]["reason"] == "资料需修改"
    assert read(r, owner, second)["version_id"] == third["version_id"]


def test_waiting_processing_and_temporary_content_removed_on_withdraw(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    created = accepted(r, owner)
    c = candidate(r, owner, created)
    doc = {"id": c["document_id"], "version_id": c["version_id"]}
    req = submit(r, owner, doc, [scope("department", a["id"])])
    assert req["state"] == "waiting_ready" and not req["ready"]
    assert grant(r, da, c).status_code == 404
    assert decide(r, da, req).status_code == 409
    assert run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
    req = read(r, da, req)
    assert req["state"] == "pending" and req["ready"]
    content = grant(r, da, c)
    assert content.status_code == 201, content.text
    url = content.json()["content_url"]
    assert r.request("GET", url, subject=subject(r, da)).content == b"original-body"
    response = r.request(
        "POST",
        f"/api/v1/approval-requests/{req['id']}/withdraw",
        {},
        subject=subject(r, owner),
        revision=req["revision"],
    )
    assert response.status_code == 200
    assert r.request("GET", url, subject=subject(r, da)).status_code == 404
    assert (
        r.request(
            "GET", f"/api/v1/approval-requests/{req['id']}", subject=subject(r, da)
        ).status_code
        == 404
    )


def test_role_vacancy_pending_then_replacement_and_owner_disabled_cancels(runtime):
    r = runtime
    owner, da, replacement, a, _ = setup(r)
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"])])
    roles(r, da, [])
    assert (
        r.request(
            "GET", f"/api/v1/approval-requests/{req['id']}", subject=subject(r, da)
        ).status_code
        == 404
    )
    assert read(r, owner, req)["state"] == "pending"
    replacement = roles(
        r,
        replacement,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    assert read(r, replacement, req)["ready"]
    response = r.request(
        "POST",
        f"/api/v1/admin/accounts/{owner['id']}/status-events",
        {"action": "disable"},
        revision=owner["revision"],
    )
    assert response.status_code == 200, response.text
    with r.factory() as db:
        assert db.get(ApprovalTarget, req["targets"][0]["id"]).state == "cancelled_owner_inactive"
    assert (
        r.request(
            "GET", f"/api/v1/approval-requests/{req['id']}", subject=subject(r, replacement)
        ).status_code
        == 404
    )


@pytest.mark.parametrize("change", ["version", "policy", "maintainer"])
def test_changed_review_basis_stales_without_grant(runtime, change):
    r = runtime
    owner, da, other, a, _ = setup(r)
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"])])
    with r.factory.begin() as db:
        row = db.get(Document, doc["id"])
        if change == "version":
            v = add_version(db, row, owner["id"], 2, "新有效版")
            row.current_version_id = v.id
            row.current_generation_id = db.scalar(
                select(IndexGeneration.id).where(IndexGeneration.version_id == v.id)
            )
        elif change == "policy":
            db.get(ProcessingPolicy, row.id).revision += 1
        else:
            row.maintainer_id = other["id"]
        row.revision += 1
        db.get(Installation, 1).revision += 1
    response = decide(r, da, req)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "REVIEW_BASIS_CHANGED"
    with r.factory() as db:
        assert db.get(ApprovalRequest, req["id"]).state == "stale"
        assert not approvals.documents.live_grants(db, doc["id"])
        assert db.scalar(select(func.count()).select_from(ApprovalDecision)) == 0


def test_decision_idempotency_etag_and_audit_atomicity(runtime, monkeypatch):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"])])
    original = approvals.record_result

    def broken(*args, **kwargs):
        raise RuntimeError("controlled audit failure")

    monkeypatch.setattr(approvals, "record_result", broken)
    key = str(uuid4())
    response = decide(r, da, req, key=key)
    assert response.status_code == 500
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ApprovalDecision)) == 0
        assert db.get(Document, doc["id"]).first_shared_at is None
        assert db.get(ApprovalRequest, req["id"]).state == "pending"
    monkeypatch.setattr(approvals, "record_result", original)
    first = decide(r, da, req, key=key)
    assert first.status_code == 200
    replay = decide(r, da, req, key=key, revision=req["revision"])
    assert (
        replay.status_code == 200 and first.json()["operation_id"] == replay.json()["operation_id"]
    )
    conflict = decide(r, da, req, key=key, decision="reject", reason="另一个命令")
    assert (
        conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    )
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ApprovalDecision)) == 1


def batch_create(r, owner, entries, key=None):
    response = r.request(
        "POST",
        "/api/v1/scope-change-batches",
        {"items": entries},
        subject=subject(r, owner),
        key=key,
    )
    assert response.status_code == 202, response.text
    return response.json()


def batch_entry(doc, target):
    return {
        "document_id": doc["id"],
        "version_id": doc["version_id"],
        "action": "open_scope",
        "target": target,
        "expected_revision": doc["revision"],
    }


def test_batch_partial_independent_permissions_results_and_replay(runtime):
    r = runtime
    owner, da, db, a, b = setup(r)
    doc = seed_document(r, owner["id"])
    entries = [batch_entry(doc, scope("department", t["id"])) for t in [a, b]]
    entries.append(batch_entry({**doc, "id": str(uuid4())}, scope("department", a["id"])))
    create_key = str(uuid4())
    made = batch_create(r, owner, entries, create_key)
    batch = made["resource"]
    assert batch["counts"] == {"pending": 2, "failed": 1}
    assert batch_create(r, owner, entries, create_key)["operation_id"] == made["operation_id"]
    visible = r.request(
        "GET", f"/api/v1/scope-change-batches/{batch['id']}", subject=subject(r, da)
    ).json()
    assert len(visible["items"]) == 1 and visible["counts"] == {"pending": 1}
    items = batch["items"][:2]
    body = {
        "items": [{"item_id": i["id"], "expected_revision": i["expected_revision"]} for i in items],
        "decision": "approve",
    }
    key = str(uuid4())
    response = r.request(
        "POST",
        f"/api/v1/scope-change-batches/{batch['id']}/decisions",
        body,
        subject=subject(r, da),
        key=key,
    )
    assert response.status_code == 200, response.text
    assert response.json()["resource"]["item_results"][items[0]["id"]] == "applied"
    # After publication to A, its responsible administrator can see this document's scope facts.
    # That management visibility does not permit approving target B.
    assert response.json()["resource"]["item_results"][items[1]["id"]] == "ACTION_FORBIDDEN"
    replay = r.request(
        "POST",
        f"/api/v1/scope-change-batches/{batch['id']}/decisions",
        body,
        subject=subject(r, da),
        key=key,
    )
    assert (
        replay.status_code == 200
        and replay.json()["operation_id"] == response.json()["operation_id"]
    )
    owner_view = r.request(
        "GET", f"/api/v1/scope-change-batches/{batch['id']}", subject=subject(r, owner)
    ).json()
    assert owner_view["counts"] == {"applied": 1, "pending": 1, "failed": 1}
    with r.factory() as session:
        assert session.scalar(select(func.count()).select_from(ApprovalRequest)) == 2
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 1


def test_department_cancellation_and_reactivation_preserves_other_target(runtime):
    r = runtime
    owner, da, db, a, b = setup(r)
    doc = seed_document(r, owner["id"])
    req = submit(r, owner, doc, [scope("department", a["id"]), scope("department", b["id"])])
    for action, revision in [("deactivate", a["revision"]), ("reactivate", a["revision"] + 1)]:
        response = r.request(
            "POST",
            f"/api/v1/admin/departments/{a['id']}/status-events",
            {"action": action},
            revision=revision,
        )
        assert response.status_code == 200, response.text
    result = read(r, owner, req)
    assert {t["state"] for t in result["targets"]} == {"pending", "cancelled_target_invalid"}
    assert decide(r, db, req, "department", b["id"]).status_code == 200
    assert (
        r.request(
            "GET", f"/api/v1/approval-requests/{req['id']}", subject=subject(r, da)
        ).status_code
        == 404
    )


def test_batch_resumes_committed_child_without_replaying_it(runtime, monkeypatch):
    r = runtime
    owner, da, _, a, _ = setup(r)
    docs = [seed_document(r, owner["id"], title=f"批次资料 {i}") for i in range(2)]
    entries = [batch_entry(d, scope("department", a["id"])) for d in docs]
    original_submit = approvals.submit
    interrupted = False

    def submit_then_lose_connection(*args, **kwargs):
        nonlocal interrupted
        op = original_submit(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise SQLAlchemyError("controlled loss after child commit")
        return op

    monkeypatch.setattr(approvals, "submit", submit_then_lose_connection)
    key = str(uuid4())
    first = r.request(
        "POST",
        "/api/v1/scope-change-batches",
        {"items": entries},
        subject=subject(r, owner),
        key=key,
    )
    assert first.status_code == 503
    batch = batch_create(r, owner, entries, key)["resource"]
    assert batch["counts"] == {"pending": 2}
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ApprovalRequest)) == 2
    original_decide = approvals.decide
    lost_decision_result = False

    def decide_then_lose_connection(*args, **kwargs):
        nonlocal lost_decision_result
        op = original_decide(*args, **kwargs)
        if not lost_decision_result:
            lost_decision_result = True
            raise SQLAlchemyError("controlled loss after grant commit")
        return op

    monkeypatch.setattr(approvals, "decide", decide_then_lose_connection)
    body = {
        "items": [
            {"item_id": i["id"], "expected_revision": i["expected_revision"]}
            for i in batch["items"]
        ],
        "decision": "approve",
    }
    decision_key = str(uuid4())
    path = f"/api/v1/scope-change-batches/{batch['id']}/decisions"
    first = r.request("POST", path, body, subject=subject(r, da), key=decision_key)
    assert first.status_code == 200 and first.json()["state"] == "pending", first.text
    second = r.request("POST", path, body, subject=subject(r, da), key=decision_key)
    assert second.status_code == 200 and second.json()["state"] == "applied", second.text
    assert second.json()["operation_id"] == first.json()["operation_id"]
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ApprovalDecision)) == 2
        assert db.scalar(select(func.count()).select_from(DocumentGrant)) == 2


def test_completed_batch_command_does_not_replay_previously_forbidden_target(runtime):
    r = runtime
    owner, da, _, a, b = setup(r)
    doc = seed_document(r, owner["id"])
    entries = [batch_entry(doc, scope("department", t["id"])) for t in [a, b]]
    batch = batch_create(r, owner, entries)["resource"]
    body = {
        "items": [
            {"item_id": i["id"], "expected_revision": i["expected_revision"]}
            for i in batch["items"]
        ],
        "decision": "approve",
    }
    path = f"/api/v1/scope-change-batches/{batch['id']}/decisions"
    key = str(uuid4())
    first = r.request("POST", path, body, subject=subject(r, da), key=key)
    assert first.status_code == 200
    da = roles(
        r,
        da,
        [
            {"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": t["id"]}
            for t in [a, b]
        ],
    )
    replay = r.request("POST", path, body, subject=subject(r, da), key=key)
    assert replay.status_code == 200
    assert replay.json()["resource"]["item_results"] == first.json()["resource"]["item_results"]
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ApprovalDecision)) == 1


def test_publication_target_inactivation_cannot_be_revived_by_reactivation(runtime):
    r = runtime
    owner, _, _, a, _ = setup(r)
    unit = new_unit(r)
    doc = seed_document(r, owner["id"], scopes=[("department", a["id"])])
    req = submit(r, owner, doc, [scope("customer_unit", unit["id"])])
    for status, revision in [("inactive", unit["revision"]), ("active", unit["revision"] + 1)]:
        changed = r.request(
            "PATCH",
            f"/api/v1/admin/customer-units/{unit['id']}",
            {"status": status},
            revision=revision,
        )
        assert changed.status_code == 200, changed.text
    with r.factory() as db:
        assert db.get(ApprovalTarget, req["targets"][0]["id"]).state == "cancelled_target_invalid"


def test_rejecting_private_batch_removes_reviewer_temporary_result(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc = seed_document(r, owner["id"])
    batch = batch_create(r, owner, [batch_entry(doc, scope("department", a["id"]))])["resource"]
    item = batch["items"][0]
    body = {
        "items": [{"item_id": item["id"], "expected_revision": item["expected_revision"]}],
        "decision": "reject",
        "reason": "不予发布",
    }
    key = str(uuid4())
    path = f"/api/v1/scope-change-batches/{batch['id']}/decisions"
    response = r.request("POST", path, body, subject=subject(r, da), key=key)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "applied" and response.json()["resource"] is None
    replay = r.request("POST", path, body, subject=subject(r, da), key=key)
    assert replay.status_code == 200 and replay.json()["resource"] is None
    assert replay.json()["operation_id"] == response.json()["operation_id"]
    assert (
        r.request(
            "GET", f"/api/v1/scope-change-batches/{batch['id']}", subject=subject(r, da)
        ).status_code
        == 404
    )
    result = r.request(
        "GET", f"/api/v1/scope-change-batches/{batch['id']}", subject=subject(r, owner)
    )
    assert result.json()["counts"] == {"rejected": 1}
