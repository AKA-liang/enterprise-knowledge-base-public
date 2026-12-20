from uuid import uuid4

import pytest
from domain_fixtures import join_unit, new_unit, subject
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from test_approvals import decide, read, scope, setup, submit
from test_document_permissions import company_admin, roles
from test_domain_postgres import creator
from test_file_intake import grant
from test_version_reviews import activation, request_action, rescan, shared, upload_next

from app.restart import documents
from app.restart.file_adapters import ControlledProcessor
from app.restart.file_worker import run_one
from app.restart.models import (
    ApprovalDecision,
    AuditEvent,
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    DocumentVersion,
    IndexGeneration,
    OutboxEvent,
    ProcessingPolicy,
    VersionCandidate,
)

pytestmark = pytest.mark.acceptance(
    "WF04",
    "WF05",
    "WF07",
    "WF08",
    "WF09",
    "WF10",
    "WF11",
    "AUTH02",
    "AUTH05",
    "API02",
    "T01",
    "T02",
    "T03",
    "INV01",
    "INV02",
    "INV05",
)


def action(r, owner, doc, name, targets=(), **kwargs):
    body = {"action": name, "version_id": doc["version_id"]}
    if targets:
        body["targets"] = targets
    return request_action(r, owner, doc, body, **kwargs)


def current(r, actor, doc):
    response = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, actor))
    assert response.status_code == 200, response.text
    return response.json()


def approve(r, actor, req, **kwargs):
    response = decide(r, actor, req, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def publish(r, owner, reviewer, doc, targets):
    approve(r, reviewer, submit(r, owner, doc, targets), checked=True)


def cross_scope(r):
    owner, da, db, a, b = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    doc, original = shared(r, owner, da, a)
    publish(r, owner, db, doc, [scope("department", b["id"])])
    return owner, da, db, kc, a, b, doc, original


def unlist(r, owner, reviewer, doc):
    req = action(r, owner, doc, "unlist")
    approve(r, reviewer, req)
    assert current(r, owner, doc)["lifecycle"] == "unlisted"
    return req


def test_scope_revocation_preserves_union_and_invalidates_old_content(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    reader = creator(r)("ordinary-reader")
    membership = r.request(
        "PUT",
        f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
        {"department_ids": [a["id"]]},
        revision=reader["revision"],
    )
    assert membership.status_code == 200
    doc, original = shared(r, owner, da, a)
    publish(r, owner, kc, doc, [scope("company")])
    issued = grant(r, reader, original).json()
    req = action(r, owner, doc, "revoke_scope", [scope("department", a["id"])])
    assert current(r, reader, doc)["lifecycle"] == "available"
    approve(r, da, req)
    assert r.request("GET", issued["content_url"], subject=subject(r, reader)).status_code == 200
    approve(r, kc, action(r, owner, doc, "revoke_scope", [scope("company")]))
    assert (
        r.client.get(
            issued["content_url"],
            headers={"X-Dev-Subject": subject(r, reader), "Range": "bytes=0-2"},
        ).status_code
        == 404
    )
    assert r.request("GET", issued["content_url"], subject=subject(r, reader)).status_code == 404
    retained = current(r, owner, doc)
    assert retained["first_shared_at"] and retained["lifecycle"] == "available"
    assert "unlist" not in retained["allowed_actions"]
    blocked = action(r, owner, doc, "unlist", expected=409)
    assert blocked.json()["error"]["code"] == "NO_RETAINED_SCOPE"
    with r.factory() as db:
        row = db.get(Document, doc["id"])
        assert documents.governance_route(db, row) == ("company", None)
        assert row.current_version_id == original["version_id"]
        assert {g.state for g in db.scalars(select(DocumentGrant))} == {"revoked"}
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 1


def test_customer_scope_revocation_keeps_independent_account_and_unit_rights(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    customer = creator(r)("customer", kind="customer")
    unit = new_unit(r)
    join_unit(r, customer, unit)
    doc, original = shared(r, owner, da, a)
    publish(
        r,
        owner,
        kc,
        doc,
        [scope("customer_unit", unit["id"]), scope("customer_account", customer["id"])],
    )
    approve(
        r, kc, action(r, owner, doc, "revoke_scope", [scope("customer_account", customer["id"])])
    )
    assert grant(r, customer, original).status_code == 201
    approve(r, kc, action(r, owner, doc, "revoke_scope", [scope("customer_unit", unit["id"])]))
    assert grant(r, customer, original).status_code == 404


def test_cross_scope_unlisting_and_partial_restore_keep_company_responsibility(runtime):
    r = runtime
    owner, da, _, kc, a, b, doc, original = cross_scope(r)
    readers = []
    for number, department in enumerate([a, b]):
        reader = creator(r)(f"reader-{number}")
        assert (
            r.request(
                "PUT",
                f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
                {"department_ids": [department["id"]]},
                revision=reader["revision"],
            ).status_code
            == 200
        )
        readers.append((reader, grant(r, reader, original).json()["content_url"]))
    issued = grant(r, owner, original).json()
    pending = action(r, owner, doc, "unlist")
    assert decide(r, da, pending).status_code == 403
    approve(r, kc, pending)
    assert r.request("GET", issued["content_url"], subject=subject(r, owner)).status_code == 404
    assert grant(r, owner, original, "preview").status_code == 404
    assert all(
        r.request("GET", url, subject=subject(r, actor)).status_code == 404
        for actor, url in readers
    )
    paused = current(r, owner, doc)
    assert {g["state"] for g in paused["scope_states"]} == {"suspended_unlisted"}
    assert paused["current_version_id"] == original["version_id"]
    req = action(
        r, owner, doc, "restore", [scope("department", a["id"]), scope("department", b["id"])]
    )
    assert {t["review_route"] for t in req["targets"]} == {"company"}
    assert decide(r, da, req, "department", a["id"]).status_code == 403
    assert grant(r, kc, original).status_code == 201
    approve(r, kc, req, kind="department", target_id=a["id"])
    partly = current(r, owner, doc)
    assert partly["lifecycle"] == "available"
    assert {g["id"]: g["state"] for g in partly["scope_states"]} == {
        a["id"]: "active",
        b["id"]: "suspended_unlisted",
    }
    assert read(r, owner, req)["state"] == "partial"
    assert [
        r.request("GET", url, subject=subject(r, actor)).status_code for actor, url in readers
    ] == [200, 404]
    assert decide(r, da, req, "department", b["id"]).status_code == 403
    approve(r, kc, req, kind="department", target_id=b["id"])
    assert all(
        r.request("GET", url, subject=subject(r, actor)).status_code == 200
        for actor, url in readers
    )
    with r.factory() as db:
        row = db.get(Document, doc["id"])
        assert row.current_version_id == original["version_id"]
        assert row.original_uploader_id == row.maintainer_id == owner["id"]
        events = list(
            db.scalars(
                select(DocumentLifecycleEvent).order_by(DocumentLifecycleEvent.document_revision)
            )
        )
        assert [e.action for e in events] == ["unlist", "restore", "restore"]
        assert {e.review_route for e in events} == {"company"}
        assert all(e.unlist_event_id == events[0].id for e in events[1:])


def test_restore_rejects_new_and_revoked_targets_and_open_cannot_bypass_recovery(runtime):
    r = runtime
    owner, da, db, _, a, b, doc, _ = cross_scope(r)
    approve(r, da, action(r, owner, doc, "revoke_scope", [scope("department", a["id"])]))
    unlist(r, owner, db, doc)
    for target in [scope("department", a["id"]), scope("company")]:
        response = action(r, owner, doc, "restore", [target], expected=409)
        assert response.json()["error"]["code"] == "SCOPE_NOT_SUSPENDED"
    # A suspended target is never silently reopened by the original open_scope contract.
    req = action(r, owner, doc, "restore", [scope("department", b["id"])])
    approve(r, db, req)
    unlist(r, owner, db, doc)
    assert (
        action(r, owner, doc, "restore", expected=400).json()["error"]["code"] == "VALIDATION_ERROR"
    )


def test_restore_target_cancelled_on_deactivation_stays_cancelled_after_reactivation(runtime):
    r = runtime
    owner, _, _, kc, a, b, doc, _ = cross_scope(r)
    unlist(r, owner, kc, doc)
    req = action(
        r, owner, doc, "restore", [scope("department", a["id"]), scope("department", b["id"])]
    )
    off = r.request(
        "POST",
        f"/api/v1/admin/departments/{a['id']}/status-events",
        {"action": "deactivate"},
        revision=a["revision"],
    )
    assert off.status_code == 200, off.text
    state = read(r, owner, req)
    assert {t["target"]["id"]: t["state"] for t in state["targets"]}[
        a["id"]
    ] == "cancelled_target_invalid"
    approve(r, kc, req, kind="department", target_id=b["id"])
    on = r.request(
        "POST",
        f"/api/v1/admin/departments/{a['id']}/status-events",
        {"action": "reactivate"},
        revision=off.json()["resource"]["revision"],
    )
    assert on.status_code == 200, on.text
    assert {t["target"]["id"]: t["state"] for t in read(r, owner, req)["targets"]}[
        a["id"]
    ] == "cancelled_target_invalid"
    assert {g["id"]: g["state"] for g in current(r, owner, doc)["scope_states"]}[
        a["id"]
    ] == "suspended_unlisted"
    retry = action(r, owner, doc, "restore", [scope("department", a["id"])])
    assert retry["id"] != req["id"] and retry["targets"][0]["review_route"] == "company"
    approve(r, kc, retry)


def test_scope_metadata_is_limited_to_current_management_responsibility(runtime):
    r = runtime
    owner, da, _, kc, a, b, doc, _ = cross_scope(r)
    reader = creator(r)("ordinary-reader")
    unit = new_unit(r)
    publish(r, owner, kc, doc, [scope("company"), scope("customer_unit", unit["id"])])
    assert current(r, reader, doc)["scope_states"] == []
    assert current(r, da, doc)["scope_states"] == [
        {"kind": "department", "id": a["id"], "state": "active", "target_active": True}
    ]
    assert {g["kind"] for g in current(r, owner, doc)["scope_states"]} == {
        "department",
        "company",
        "customer_unit",
    }
    assert b["id"] not in str(current(r, da, doc)["scope_states"])
    assert unit["id"] not in str(current(r, da, doc)["scope_states"])


def test_restrictive_actions_work_while_isolated_but_restore_requires_safety(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, original = shared(r, owner, da, a)
    rescan(r, original["version_id"], "infected")
    req = action(r, owner, doc, "unlist")
    assert req["ready"] and not req["content_available"]
    approve(r, da, req)
    restore = action(r, owner, doc, "restore", [scope("department", a["id"])])
    assert restore["state"] == "waiting_ready" and not restore["ready"]
    assert grant(r, da, original).status_code == 404
    assert decide(r, da, restore).status_code == 409
    withdrawn = r.request(
        "POST",
        f"/api/v1/approval-requests/{restore['id']}/withdraw",
        {},
        revision=read(r, owner, restore)["revision"],
        subject=subject(r, owner),
    )
    assert withdrawn.status_code == 200
    approve(r, da, action(r, owner, doc, "revoke_scope", [scope("department", a["id"])]))
    assert current(r, owner, doc)["lifecycle"] == "unlisted"


def test_unlisting_invalidates_pending_versions_and_preserves_all_accepted_originals(runtime):
    r = runtime
    owner, da, _, a, b = setup(r)
    doc, original = shared(r, owner, da, a)
    _, newer = upload_next(r, owner, doc)
    version_req = activation(r, owner, doc, newer)
    scope_req = submit(r, owner, doc, [scope("department", b["id"])])
    unlist(r, owner, da, doc)
    assert read(r, owner, version_req)["state"] == "stale"
    assert read(r, owner, scope_req)["state"] == "stale"
    assert grant(r, owner, newer).status_code == 404
    assert grant(r, owner, original).status_code == 404
    with r.factory() as db:
        row = db.get(Document, doc["id"])
        assert row.current_version_id == original["version_id"]
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 2
        assert db.get(VersionCandidate, newer["id"]).state == "ready"
        assert (
            db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "document.unlisted.applied")
            )
            == 1
        )


@pytest.mark.parametrize("change", ["policy", "generation", "maintainer"])
def test_restore_rechecks_current_basis_before_any_scope_change(runtime, change):
    r = runtime
    owner, da, _, a, _ = setup(r)
    replacement = creator(r)("replacement")
    doc, _ = shared(r, owner, da, a)
    unlist(r, owner, da, doc)
    req = action(r, owner, doc, "restore", [scope("department", a["id"])])
    with r.factory.begin() as db:
        row = db.get(Document, doc["id"])
        if change == "policy":
            db.get(ProcessingPolicy, doc["id"]).revision += 1
        elif change == "generation":
            generation = IndexGeneration(
                version_id=doc["version_id"], profile_ref="controlled-fixture", state="ready"
            )
            db.add(generation)
            db.flush()
            row.current_generation_id = generation.id
        else:
            row.maintainer_id = replacement["id"]
        row.revision += 1
    response = decide(r, da, req)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "REVIEW_BASIS_CHANGED"
    assert read(r, owner, req)["state"] == "stale"
    with r.factory() as db:
        assert db.get(Document, doc["id"]).lifecycle == "unlisted"
        assert db.scalar(select(DocumentGrant)).state == "suspended_unlisted"


@pytest.mark.parametrize("action_name", ["unlist", "restore", "revoke_scope"])
def test_lifecycle_audit_failure_rolls_back_effect_and_decision(runtime, monkeypatch, action_name):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, _ = shared(r, owner, da, a)
    if action_name == "restore":
        unlist(r, owner, da, doc)
    req = action(
        r,
        owner,
        doc,
        action_name,
        [] if action_name == "unlist" else [scope("department", a["id"])],
    )
    before = current(r, owner, doc)
    session_class = Session
    original = session_class.flush
    blocked = {
        "unlist": "document.unlisted.applied",
        "restore": "document.restored.applied",
        "revoke_scope": "document.scope_revoked.applied",
    }[action_name]

    def fail(db, *args, **kwargs):
        if any(isinstance(row, AuditEvent) and row.action == blocked for row in db.new):
            raise SQLAlchemyError("controlled unavailable audit storage")
        return original(db, *args, **kwargs)

    monkeypatch.setattr(session_class, "flush", fail)
    command_key = str(uuid4())
    response = decide(r, da, req, key=command_key)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    after = current(r, owner, doc)
    assert (after["revision"], after["lifecycle"], after["scope_states"]) == (
        before["revision"],
        before["lifecycle"],
        before["scope_states"],
    )
    with r.factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(ApprovalDecision)
                .where(ApprovalDecision.request_id == req["id"])
            )
            == 0
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(DocumentLifecycleEvent)
                .where(DocumentLifecycleEvent.approval_request_id == req["id"])
            )
            == 0
        )
    monkeypatch.setattr(session_class, "flush", original)
    approve(r, da, req, key=command_key)


def test_public_restore_requires_fresh_content_check_and_self_review_records_facts(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    doc, _ = shared(r, owner, da, a)
    publish(r, owner, kc, doc, [scope("public")])
    unlist(r, owner, kc, doc)
    req = action(r, kc, doc, "restore", [scope("public")])
    assert decide(r, kc, req).json()["error"]["code"] == "PUBLIC_REVIEW_REQUIRED"
    approve(r, kc, req, checked=True)
    with r.factory() as db:
        decision = db.scalar(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
        )
        assert decision.actor_id == kc["id"] and decision.public_content_checked
        assert [s["kind"] for s in decision.after_scopes] == ["public"]
        assert (
            db.scalar(select(DocumentGrant).where(DocumentGrant.target_kind == "department")).state
            == "suspended_unlisted"
        )
    response = submit(r, owner, doc, [scope("department", a["id"])], expected=409)
    assert response.json()["error"]["code"] == "SCOPE_REQUIRES_RESTORE"


def test_unlisting_role_vacancy_waits_for_current_department_replacement(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, _ = shared(r, owner, da, a)
    req = action(r, owner, doc, "unlist")
    roles(r, da, [])
    assert read(r, owner, req)["state"] == "pending"
    assert r.request("GET", "/api/v1/approval-requests").json()["items"] == []
    replacement = roles(
        r,
        creator(r)("replacement-reviewer"),
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    approve(r, replacement, req)
    assert current(r, owner, doc)["lifecycle"] == "unlisted"


def test_batch_revoke_and_restore_keep_actions_and_original_item_keys(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, _ = shared(r, owner, da, a)
    body = {
        "items": [
            {
                "document_id": doc["id"],
                "version_id": doc["version_id"],
                "action": "revoke_scope",
                "target": scope("department", a["id"]),
                "expected_revision": current(r, owner, doc)["revision"],
            },
            {
                "document_id": str(uuid4()),
                "version_id": str(uuid4()),
                "action": "revoke_scope",
                "target": scope("department", a["id"]),
                "expected_revision": 1,
            },
        ]
    }
    key = str(uuid4())
    result = r.request(
        "POST", "/api/v1/scope-change-batches", body, key=key, subject=subject(r, owner)
    )
    assert result.status_code == 202, result.text
    batch = result.json()["resource"]
    assert {i["action"] for i in batch["items"]} == {"revoke_scope"}
    assert batch["counts"] == {"pending": 1, "failed": 1}
    item = next(i for i in batch["items"] if i["state"] == "pending")
    decision = {
        "decision": "approve",
        "items": [{"item_id": item["id"], "expected_revision": item["expected_revision"]}],
    }
    assert (
        r.request(
            "POST",
            f"/api/v1/scope-change-batches/{batch['id']}/decisions",
            decision,
            subject=subject(r, da),
        ).status_code
        == 200
    )
    replay = r.request(
        "POST", "/api/v1/scope-change-batches", body, key=key, subject=subject(r, owner)
    )
    assert (
        replay.status_code == 202 and replay.json()["operation_id"] == result.json()["operation_id"]
    )
    # Reopen by a new approved command, then recover only the subsequently paused scope.
    publish(r, owner, da, doc, [scope("department", a["id"])])
    unlist(r, owner, da, doc)
    item = {
        "document_id": doc["id"],
        "version_id": doc["version_id"],
        "action": "restore",
        "target": scope("department", a["id"]),
        "expected_revision": current(r, owner, doc)["revision"],
    }
    restored = r.request(
        "POST", "/api/v1/scope-change-batches", {"items": [item]}, subject=subject(r, owner)
    )
    assert restored.status_code == 202, restored.text
    item = restored.json()["resource"]["items"][0]
    assert item["action"] == "restore" and item["state"] == "pending"


def test_new_unlisting_cycle_invalidates_old_review_without_losing_retained_pauses(runtime):
    r = runtime
    owner, da, _, kc, a, b, doc, _ = cross_scope(r)
    unlist(r, owner, kc, doc)
    req = action(
        r, owner, doc, "restore", [scope("department", a["id"]), scope("department", b["id"])]
    )
    approve(r, kc, req, kind="department", target_id=a["id"])
    unlist(r, owner, da, doc)
    assert {t["target"]["id"]: t["state"] for t in read(r, owner, req)["targets"]}[
        b["id"]
    ] == "stale"
    # B was never revoked; another unlisting must retain its explicit recovery path.
    fresh = action(
        r, owner, doc, "restore", [scope("department", a["id"]), scope("department", b["id"])]
    )
    assert fresh["id"] != req["id"]
    assert {t["review_route"] for t in fresh["targets"]} == {"company"}
    approve(r, kc, fresh)
    assert {g["state"] for g in current(r, owner, doc)["scope_states"]} == {"active"}


@pytest.mark.parametrize("kind", ["customer_unit", "customer_account"])
def test_customer_recovery_cancellation_does_not_revive_on_target_reactivation(runtime, kind):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    target = (
        new_unit(r) if kind == "customer_unit" else creator(r)("customer-target", kind="customer")
    )
    doc, _ = shared(r, owner, da, a)
    publish(r, owner, kc, doc, [scope(kind, target["id"])])
    unlist(r, owner, kc, doc)
    req = action(
        r, owner, doc, "restore", [scope(kind, target["id"]), scope("department", a["id"])]
    )
    for state in ["inactive", "active"]:
        if kind == "customer_unit":
            response = r.request(
                "PATCH",
                f"/api/v1/admin/customer-units/{target['id']}",
                {"status": state},
                revision=target["revision"],
            )
        else:
            response = r.request(
                "POST",
                f"/api/v1/admin/accounts/{target['id']}/status-events",
                {"action": "disable" if state == "inactive" else "enable"},
                revision=target["revision"],
            )
        assert response.status_code == 200, response.text
        target = response.json()["resource"]
    row = read(r, owner, req)
    assert {t["target"]["kind"]: t["state"] for t in row["targets"]}[
        kind
    ] == "cancelled_target_invalid"
    approve(r, kc, req, kind="department", target_id=a["id"])
    assert {g["kind"]: g["state"] for g in current(r, owner, doc)["scope_states"]}[
        kind
    ] == "suspended_unlisted"


def test_unlisting_during_processing_rejects_the_late_generation(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, newer = upload_next(r, owner, doc, process=False)
    req = activation(r, owner, doc, newer)

    class LateProcessor(ControlledProcessor):
        def process(self, data):
            unlist(r, owner, da, doc)
            return super().process(data)

    assert run_one(r.factory, r.settings, processor=LateProcessor(r.settings))
    assert read(r, owner, req)["state"] == "stale"
    with r.factory() as db:
        candidate = db.get(VersionCandidate, newer["id"])
        assert candidate.state == "blocked" and candidate.generation_id is None
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]
        assert db.scalar(select(func.count()).select_from(IndexGeneration)) == 1
