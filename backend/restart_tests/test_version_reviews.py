import pytest
from domain_fixtures import subject
from sqlalchemy import func, select
from test_approvals import decide, read, scope, setup, submit
from test_document_permissions import company_admin
from test_domain_postgres import creator
from test_file_intake import ControlledScanner, accepted, activated, candidate, grant, send_parts

from app.restart import approvals, version_reviews
from app.restart.file_adapters import ControlledProcessor
from app.restart.file_worker import enqueue_rescan, run_one
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    Document,
    DocumentGrant,
    DocumentVersion,
    Installation,
    OutboxEvent,
    ProcessingPolicy,
    ScanReceipt,
    VersionCandidate,
    VersionSafetyState,
)

pytestmark = pytest.mark.acceptance(
    "WF02", "WF03", "WF04", "WF05", "WF06", "WF10", "WF11", "FMT06", "INV01", "INV02", "INV05"
)


def shared(r, owner, reviewer, dep):
    created = activated(r, owner)
    c = candidate(r, owner, created)
    doc = {"id": c["document_id"], "version_id": c["version_id"]}
    req = submit(r, owner, doc, [scope("department", dep["id"])])
    result = decide(r, reviewer, req)
    assert result.status_code == 200, result.text
    return doc, c


def upload_next(r, owner, doc, data=b"new original", process=True):
    current = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, owner)).json()
    response = r.request(
        "POST",
        "/api/v1/uploads",
        {
            "document_id": doc["id"],
            "title": "新版本标题",
            "filename": "new.txt",
            "size": len(data),
            "declared_format": "txt",
        },
        revision=current["revision"],
        subject=subject(r, owner),
    )
    assert response.status_code == 201, response.text
    made = response.json()
    send_parts(r, owner, made, data)
    assert run_one(r.factory, r.settings, scanner=ControlledScanner())
    if process:
        assert run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
    return made, candidate(r, owner, made)


def request_action(r, owner, doc, body, *, expected=201, key=None):
    current = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, owner))
    assert current.status_code == 200, current.text
    response = r.request(
        "POST",
        f"/api/v1/documents/{doc['id']}/approval-requests",
        body,
        revision=current.json()["revision"],
        subject=subject(r, owner),
        key=key,
    )
    assert response.status_code == expected, response.text
    return response.json()["resource"] if expected == 201 else response


def activation(r, owner, doc, c, **kwargs):
    return request_action(
        r,
        owner,
        doc,
        {"action": "activate_version", "candidate_id": c["id"], "version_id": c["version_id"]},
        **kwargs,
    )


def rescan(r, version_id, outcome):
    with r.factory() as db:
        enqueue_rescan(db, r.settings, version_id)
    assert run_one(r.factory, r.settings, scanner=ControlledScanner(outcome))


def recovery(r, owner, doc, version_id, *, expected=201, key=None, receipt_id=None):
    with r.factory() as db:
        safety = db.get(VersionSafetyState, version_id)
        receipt_id = receipt_id or safety.latest_receipt_id
    return request_action(
        r,
        owner,
        doc,
        {
            "action": "restore_version_safety",
            "version_id": version_id,
            "scan_receipt_id": receipt_id,
        },
        expected=expected,
        key=key,
    )


def test_single_department_activation_keeps_old_until_atomic_decision(runtime):
    r = runtime
    owner, da, other, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    assert new["generation_id"] and new["state"] == "ready"
    reader = creator(r)("ordinary-reader")
    assert (
        r.request(
            "PUT",
            f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
            {"department_ids": [a["id"]]},
            revision=reader["revision"],
        ).status_code
        == 200
    )
    assert grant(r, reader, old).status_code == 201
    assert grant(r, reader, new).status_code == 404
    req = activation(r, owner, doc, new)
    assert req["state"] == "pending" and req["targets"][0]["target"]["kind"] == "document"
    assert (
        r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, owner)).json()[
            "current_version_id"
        ]
        == old["version_id"]
    )
    unauthorized = r.request(
        "POST",
        f"/api/v1/approval-requests/{req['id']}/decisions",
        {"target_item_ids": [req["targets"][0]["id"]], "decision": "approve"},
        revision=req["revision"],
        subject=subject(r, other),
    )
    assert unauthorized.status_code in {403, 404}
    response = decide(r, da, req)
    assert response.status_code == 200, response.text
    assert grant(r, reader, new).status_code == 201
    assert grant(r, reader, old).status_code == 404
    with r.factory() as db:
        row = db.get(Document, doc["id"])
        assert (row.current_version_id, row.current_generation_id, row.title) == (
            new["version_id"],
            new["generation_id"],
            "新版本标题",
        )
        assert row.maintainer_id == row.original_uploader_id == owner["id"]
        assert db.get(VersionCandidate, new["id"]).state == "activated"
        assert len(approvals.documents.live_grants(db, doc["id"])) == 1
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 2
        assert (
            db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(
                    OutboxEvent.aggregate_id == doc["id"],
                    OutboxEvent.event_type == "document.version_activated.applied",
                )
            )
            == 2
        )


def test_multiple_scopes_company_review_replaces_one_shared_pointer(runtime):
    r = runtime
    owner, da, db, a, b = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    doc, old = shared(r, owner, da, a)
    second = submit(r, owner, doc, [scope("department", b["id"])])
    assert decide(r, db, second).status_code == 200
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    assert req["targets"][0]["review_route"] == "company"
    forbidden = decide(r, da, req)
    assert forbidden.status_code == 403
    assert decide(r, kc, req).status_code == 200
    with r.factory() as session:
        assert session.get(Document, doc["id"]).current_version_id == new["version_id"]
        assert len(approvals.documents.live_grants(session, doc["id"])) == 2


def test_rejection_releases_candidate_reapply_same_version_and_no_overwrite(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    made, new = upload_next(r, owner, doc)
    first = activation(r, owner, doc, new)
    assert decide(r, da, first, decision="reject", reason="补充说明后再申请").status_code == 200
    assert candidate(r, owner, made)["state"] == "rejected"
    second = activation(r, owner, doc, new)
    assert second["id"] != first["id"] and second["version_id"] == first["version_id"]
    assert read(r, owner, first)["targets"][0]["decision"]["reason"] == "补充说明后再申请"
    assert decide(r, da, second, decision="reject", reason="保持原稿").status_code == 200
    _, changed = upload_next(r, owner, doc, data=b"changed bytes")
    assert changed["version_id"] != new["version_id"]
    conflict = activation(r, owner, doc, new, expected=409)
    assert conflict.json()["error"]["code"] == "CANDIDATE_IN_PROGRESS"
    assert grant(r, owner, new).status_code == 201
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 3


def test_waiting_activation_binds_completed_generation_and_withdraw_stops_late_job(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    made, new = upload_next(r, owner, doc, process=False)
    req = activation(r, owner, doc, new)
    assert req["state"] == "waiting_ready" and req["generation_id"] is None
    run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
    req = read(r, owner, req)
    assert req["ready"] and req["generation_id"]
    assert candidate(r, owner, made)["state"] == "pending_review"
    withdrawn = r.request(
        "POST",
        f"/api/v1/approval-requests/{req['id']}/withdraw",
        {},
        revision=req["revision"],
        subject=subject(r, owner),
    )
    assert withdrawn.status_code == 200
    assert candidate(r, owner, made)["state"] == "withdrawn"
    later, c = upload_next(r, owner, doc, process=False)
    req = activation(r, owner, doc, c)

    def cancel_during_processing():
        current = read(r, owner, req)
        assert (
            r.request(
                "POST",
                f"/api/v1/approval-requests/{req['id']}/withdraw",
                {},
                revision=current["revision"],
                subject=subject(r, owner),
            ).status_code
            == 200
        )

    class DelayedProcessor(ControlledProcessor):
        def process(self, data):
            cancel_during_processing()
            return super().process(data)

    run_one(r.factory, r.settings, processor=DelayedProcessor(r.settings))
    assert candidate(r, owner, later)["state"] == "withdrawn"
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]


@pytest.mark.parametrize("change", ["scope", "policy", "generation"])
def test_activation_stale_basis_cannot_switch_version(runtime, change):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    with r.factory.begin() as db:
        if change == "scope":
            row = db.scalar(select(DocumentGrant).where(DocumentGrant.document_id == doc["id"]))
            row.revision += 1
        elif change == "policy":
            db.get(ProcessingPolicy, doc["id"]).revision += 1
        else:
            db.get(VersionCandidate, new["id"]).generation_id = None
        db.get(Installation, 1).revision += 1
    response = decide(r, da, req)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "REVIEW_BASIS_CHANGED"
    )
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]
        assert db.get(ApprovalRequest, req["id"]).state == "stale"


def test_zero_live_scopes_requires_company_review_without_new_grants(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    kc = company_admin(r, creator(r)("zero-scope-reviewer"))
    doc, old = shared(r, owner, da, a)
    with r.factory.begin() as db:
        db.scalar(
            select(DocumentGrant).where(DocumentGrant.document_id == doc["id"])
        ).state = "revoked"
        db.get(Document, doc["id"]).authorization_revision += 1
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    assert req["targets"][0]["review_route"] == "company"
    assert decide(r, kc, req).status_code == 200
    with r.factory() as db:
        assert not approvals.documents.live_grants(db, doc["id"])
        assert db.get(Document, doc["id"]).first_shared_at is not None


def test_private_safety_recovery_direct_and_old_receipt_rejected(runtime):
    r = runtime
    owner, _, _, _, _ = setup(r)
    made = activated(r, owner)
    c = candidate(r, owner, made)
    doc = {"id": c["document_id"], "version_id": c["version_id"]}
    with r.factory() as db:
        old_receipt = db.get(VersionSafetyState, c["version_id"]).effective_receipt_id
    rescan(r, c["version_id"], "infected")
    assert (
        recovery(r, owner, doc, c["version_id"], receipt_id=old_receipt, expected=409).json()[
            "error"
        ]["code"]
        == "SCAN_REQUIRED"
    )
    rescan(r, c["version_id"], "passed")
    assert grant(r, owner, c).status_code == 409
    req = recovery(r, owner, doc, c["version_id"])
    assert req["state"] == "applied" and req["targets"][0]["review_route"] == "personal"
    assert grant(r, owner, c).status_code == 201
    with r.factory() as db:
        assert db.get(Document, doc["id"]).first_shared_at is None
        assert db.scalar(select(func.count()).select_from(DocumentGrant)) == 0


def test_shared_safety_recovery_requires_current_review_and_preserves_unlisted(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    rescan(r, old["version_id"], "infected")
    rescan(r, old["version_id"], "passed")
    with r.factory.begin() as db:
        db.get(Document, doc["id"]).lifecycle = "unlisted"
        db.scalar(
            select(DocumentGrant).where(DocumentGrant.document_id == doc["id"])
        ).state = "suspended_unlisted"
    req = recovery(r, owner, doc, old["version_id"])
    assert req["state"] == "pending" and req["targets"][0]["review_route"] == "department"
    assert decide(r, da, req).status_code == 200
    with r.factory() as db:
        row = db.get(Document, doc["id"])
        assert row.lifecycle == "unlisted" and row.current_version_id == old["version_id"]
        assert not approvals.documents.live_grants(db, doc["id"])
        assert db.get(VersionSafetyState, old["version_id"]).state == "passed"
    assert grant(r, owner, old).status_code == 404


def test_recovery_stale_receipt_and_real_evidence_required_outside_test(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    rescan(r, old["version_id"], "infected")
    rescan(r, old["version_id"], "passed")
    with r.factory() as db:
        assert (
            version_reviews.recovery_receipt(
                db,
                r.settings.model_copy(update={"environment": "local"}),
                db.get(DocumentVersion, old["version_id"]),
            )
            is None
        )
    req = recovery(r, owner, doc, old["version_id"])
    rescan(r, old["version_id"], "passed")
    response = decide(r, da, req)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "REVIEW_BASIS_CHANGED"
    )
    with r.factory() as db:
        assert db.get(VersionSafetyState, old["version_id"]).state == "isolated"


def test_recovery_of_historical_version_does_not_switch_current_pointer(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    assert decide(r, da, req).status_code == 200
    rescan(r, old["version_id"], "infected")
    rescan(r, old["version_id"], "passed")
    req = recovery(r, owner, doc, old["version_id"])
    assert decide(r, da, req).status_code == 200
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == new["version_id"]
        assert db.get(VersionSafetyState, new["version_id"]).state == "passed"


def test_current_maintainer_does_not_gain_old_activated_original(runtime):
    r = runtime
    owner, da, new_maintainer, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    assert decide(r, da, activation(r, owner, doc, new)).status_code == 200
    current = r.request("GET", f"/api/v1/documents/{doc['id']}", subject=subject(r, da)).json()
    response = r.request(
        "POST",
        f"/api/v1/documents/{doc['id']}/maintenance-assignments",
        {"new_maintainer_user_id": new_maintainer["id"]},
        revision=current["revision"],
        subject=subject(r, da),
    )
    assert response.status_code == 200
    assert grant(r, new_maintainer, old).status_code == 404
    assert grant(r, new_maintainer, new).status_code == 201


def test_activation_audit_failure_rolls_back_pointer_candidate_and_decision(runtime, monkeypatch):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    original = approvals.record_result

    def broken(*args, **kwargs):
        raise RuntimeError("controlled audit failure")

    monkeypatch.setattr(approvals, "record_result", broken)
    assert decide(r, da, req).status_code == 500
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]
        assert db.get(VersionCandidate, new["id"]).state == "pending_review"
        assert not db.scalar(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
        )
    monkeypatch.setattr(approvals, "record_result", original)
    assert decide(r, da, req).status_code == 200


def test_public_version_requires_content_check_and_maintainer_self_review(runtime):
    r = runtime
    owner, da, _, a, _ = setup(r)
    owner = company_admin(r, owner)
    doc, old = shared(r, owner, da, a)
    public = submit(r, owner, doc, [scope("public")])
    assert decide(r, owner, public, checked=True).status_code == 200
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    assert decide(r, owner, req).status_code == 400
    assert decide(r, owner, req, checked=True).status_code == 200
    with r.factory() as db:
        d = db.scalar(select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"]))
        assert d.actor_id == owner["id"] and d.public_content_checked
        assert len(approvals.documents.live_grants(db, doc["id"])) == 2


def test_recovery_audit_failure_keeps_isolation(runtime, monkeypatch):
    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    rescan(r, old["version_id"], "infected")
    rescan(r, old["version_id"], "passed")
    req = recovery(r, owner, doc, old["version_id"])

    def broken(*args, **kwargs):
        raise RuntimeError("controlled recovery audit failure")

    monkeypatch.setattr(approvals, "record_result", broken)
    assert decide(r, da, req).status_code == 500
    with r.factory() as db:
        safety = db.get(VersionSafetyState, old["version_id"])
        assert safety.state == "isolated" and safety.effective_receipt_id != req["scan_receipt_id"]
        assert db.get(ApprovalRequest, req["id"]).state == "pending"
        assert not db.scalar(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
        )


def test_late_passed_scan_cannot_replace_new_infection_fact(runtime):
    r = runtime
    owner, _, _, _, _ = setup(r)
    made = activated(r, owner)
    c = candidate(r, owner, made)
    with r.factory() as db:
        enqueue_rescan(db, r.settings, c["version_id"])

    def newer_infection():
        rescan(r, c["version_id"], "infected")

    assert run_one(
        r.factory, r.settings, scanner=ControlledScanner("passed", callback=newer_infection)
    )
    with r.factory() as db:
        safety = db.get(VersionSafetyState, c["version_id"])
        assert (
            safety.state == "isolated"
            and db.get(ScanReceipt, safety.latest_receipt_id).result == "infected"
        )
    assert grant(r, owner, c).status_code == 409


def test_changed_bytes_cannot_be_activated_with_old_scan(runtime):
    from app.restart.file_store import FileStore
    from app.restart.models import FileObject

    r = runtime
    owner, da, _, a, _ = setup(r)
    doc, old = shared(r, owner, da, a)
    _, new = upload_next(r, owner, doc)
    req = activation(r, owner, doc, new)
    with r.factory() as db:
        version = db.get(DocumentVersion, new["version_id"])
        ref = db.get(FileObject, version.object_id).storage_ref
    FileStore(r.settings).path(ref).write_bytes(b"tampered bytes")
    response = decide(r, da, req)
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "OBJECT_CONTENT_MISMATCH"
    )
    with r.factory() as db:
        assert db.get(Document, doc["id"]).current_version_id == old["version_id"]


def test_private_recovery_requires_actual_owner_even_if_maintainer_changes(runtime):
    r = runtime
    owner, da, _, _, _ = setup(r)
    made = activated(r, owner)
    c = candidate(r, owner, made)
    doc = {"id": c["document_id"], "version_id": c["version_id"]}
    rescan(r, c["version_id"], "infected")
    rescan(r, c["version_id"], "passed")
    with r.factory.begin() as db:
        db.get(Document, doc["id"]).maintainer_id = da["id"]
    response = recovery(r, da, doc, c["version_id"], expected=404)
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert recovery(r, owner, doc, c["version_id"])["state"] == "applied"


def test_failed_rescan_invalidates_earlier_pass_for_recovery(runtime):
    r = runtime
    owner, _, _, _, _ = setup(r)
    made = activated(r, owner)
    c = candidate(r, owner, made)
    doc = {"id": c["document_id"], "version_id": c["version_id"]}
    rescan(r, c["version_id"], "infected")
    rescan(r, c["version_id"], "passed")
    with r.factory() as db:
        passed = db.get(VersionSafetyState, c["version_id"]).latest_receipt_id
        enqueue_rescan(db, r.settings, c["version_id"])

    class UnreachableScanner(ControlledScanner):
        def scan(self, data, sha256):
            raise RuntimeError("controlled scanner unavailable")

    run_one(r.factory, r.settings, scanner=UnreachableScanner())
    assert (
        recovery(r, owner, doc, c["version_id"], receipt_id=passed, expected=409).json()["error"][
            "code"
        ]
        == "SCAN_REQUIRED"
    )
    with r.factory() as db:
        safety = db.get(VersionSafetyState, c["version_id"])
        assert safety.state == "isolated" and safety.latest_receipt_id is None


def test_safety_loss_during_private_processing_prevents_activation(runtime):
    r = runtime
    owner, _, _, _, _ = setup(r)
    made = accepted(r, owner)
    c = candidate(r, owner, made)

    class InterruptedProcessor(ControlledProcessor):
        def process(self, data):
            rescan(r, c["version_id"], "infected")
            return super().process(data)

    run_one(r.factory, r.settings, processor=InterruptedProcessor(r.settings))
    current = candidate(r, owner, made)
    assert current["state"] == "blocked" and current["safe_error"] == "SCAN_REQUIRED"
    with r.factory() as db:
        assert db.get(Document, c["document_id"]).current_version_id is None
        assert db.get(VersionCandidate, c["id"]).generation_id is None
