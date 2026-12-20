from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
import test_approvals as cases
from domain_fixtures import seed_document, subject
from sqlalchemy import func, select
from test_document_permissions import roles
from test_postgres import parallel

from app.restart import approvals, database, service
from app.restart.database import lock_installation
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalTarget,
    Department,
    Document,
    DocumentGrant,
    RoleAssignment,
    User,
    now,
)
from app.restart.schemas import DepartmentStatus

pytestmark = pytest.mark.acceptance(
    "WF01", "WF05", "WF07", "WF08", "WF10", "API02", "T01", "T02", "T03"
)


@pytest.mark.parametrize(
    "scenario",
    [
        cases.test_multidepartment_independent_results_and_private_queue,
        cases.test_prerequisite_and_company_customer_public_review,
        cases.test_self_review_records_three_facts_and_system_role_not_review,
        cases.test_withdraw_only_unapplied_and_new_request_keeps_rejection,
        cases.test_waiting_processing_and_temporary_content_removed_on_withdraw,
        cases.test_role_vacancy_pending_then_replacement_and_owner_disabled_cancels,
        cases.test_batch_partial_independent_permissions_results_and_replay,
        cases.test_department_cancellation_and_reactivation_preserves_other_target,
        cases.test_completed_batch_command_does_not_replay_previously_forbidden_target,
        cases.test_publication_target_inactivation_cannot_be_revived_by_reactivation,
        cases.test_rejecting_private_batch_removes_reviewer_temporary_result,
    ],
)
def test_native_review_scenarios(postgres_runtime, scenario):
    scenario(postgres_runtime)


def test_native_competing_reviewers_first_valid_decision(postgres_runtime):
    r = postgres_runtime
    owner, da, db, a, _ = cases.setup(r)
    db = roles(
        r,
        db,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    doc = seed_document(r, owner["id"])
    req = cases.submit(r, owner, doc, [cases.scope("department", a["id"])])
    path = f"/api/v1/approval-requests/{req['id']}/decisions"
    results = parallel(
        r,
        lambda i: r.request(
            "POST",
            path,
            {
                "target_item_ids": [req["targets"][0]["id"]],
                "decision": "approve" if i == 0 else "reject",
                "reason": "真实并发的首个决定",
            },
            revision=req["revision"],
            subject=subject(r, [da, db][i]),
        ),
    )
    assert sum(s.status_code == 200 for s in results) == 1
    assert all(s.status_code in {200, 404, 409} for s in results)
    with r.factory() as session:
        decision = session.scalar(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
        )
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 1
        assert session.scalar(select(func.count()).select_from(DocumentGrant)) == (
            1 if decision.decision == "approve" else 0
        )


@pytest.mark.parametrize("change", ["role", "department", "owner"])
def test_native_recheck_after_waiting_for_commit_lock(postgres_runtime, monkeypatch, change):
    r = postgres_runtime
    owner, da, _, a, _ = cases.setup(r)
    doc = seed_document(r, owner["id"])
    req = cases.submit(r, owner, doc, [cases.scope("department", a["id"])])
    reviewer_subject = subject(r, da)
    entered = Event()
    original = database.lock_installation

    def observe(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(database, "lock_installation", observe)
    with r.factory() as blocking, ThreadPoolExecutor(max_workers=1) as pool:
        marker = lock_installation(blocking)
        attempt = pool.submit(
            r.request,
            "POST",
            f"/api/v1/approval-requests/{req['id']}/decisions",
            {"target_item_ids": [req["targets"][0]["id"]], "decision": "approve"},
            revision=req["revision"],
            subject=reviewer_subject,
        )
        try:
            assert entered.wait(timeout=5)
            if change == "role":
                role = blocking.scalar(
                    select(RoleAssignment).where(
                        RoleAssignment.user_id == da["id"], RoleAssignment.valid_to.is_(None)
                    )
                )
                role.valid_to = now()
                blocking.get(User, da["id"]).access_revision += 1
                marker.revision += 1
                blocking.commit()
            elif change == "department":
                payload = DepartmentStatus(action="deactivate")
                service.local_command(
                    blocking,
                    r.settings,
                    actor_id=r.admin_id,
                    method="POST",
                    route=f"/api/v1/admin/departments/{a['id']}/status-events",
                    key=str(uuid4()),
                    payload=payload,
                    action="department.deactivate",
                    request_id=str(uuid4()),
                    model=Department,
                    target_id=a["id"],
                    if_match='"v1"',
                    mutate=lambda row: service.department_status(blocking, row, payload),
                )
            else:
                blocking.get(User, owner["id"]).status = "disabled"
                marker.revision += 1
                blocking.commit()
        finally:
            blocking.rollback()
        response = attempt.result(timeout=15)
    assert response.status_code in {403, 404}, response.text
    with r.factory() as session:
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 0
        assert session.get(Document, doc["id"]).first_shared_at is None
        if change == "department":
            assert (
                session.get(ApprovalTarget, req["targets"][0]["id"]).state
                == "cancelled_target_invalid"
            )


def test_native_approval_committed_before_deactivation_keeps_fact(postgres_runtime):
    r = postgres_runtime
    owner, da, _, a, _ = cases.setup(r)
    doc = seed_document(r, owner["id"])
    req = cases.submit(r, owner, doc, [cases.scope("department", a["id"])])
    assert cases.decide(r, da, req).status_code == 200
    response = r.request(
        "POST",
        f"/api/v1/admin/departments/{a['id']}/status-events",
        {"action": "deactivate"},
        revision=a["revision"],
    )
    assert response.status_code == 200
    with r.factory() as db:
        assert db.get(ApprovalTarget, req["targets"][0]["id"]).state == "applied"
        assert db.get(ApprovalRequest, req["id"]).state == "applied"
        assert not approvals.documents.live_grants(db, doc["id"])


def test_native_audit_and_grant_rollback(postgres_runtime, monkeypatch):
    cases.test_decision_idempotency_etag_and_audit_atomicity(postgres_runtime, monkeypatch)


def test_native_batch_recovers_between_child_commit_and_result(postgres_runtime, monkeypatch):
    cases.test_batch_resumes_committed_child_without_replaying_it(postgres_runtime, monkeypatch)
