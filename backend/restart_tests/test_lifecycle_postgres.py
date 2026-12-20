from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import test_lifecycle_reviews as cases
from domain_fixtures import subject
from sqlalchemy import func, select
from test_document_permissions import roles
from test_postgres import parallel

from app.restart import database
from app.restart.database import lock_installation
from app.restart.models import (
    ApprovalDecision,
    Department,
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    ProcessingPolicy,
    RoleAssignment,
    now,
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


@pytest.mark.parametrize(
    "scenario",
    [
        cases.test_scope_revocation_preserves_union_and_invalidates_old_content,
        cases.test_customer_scope_revocation_keeps_independent_account_and_unit_rights,
        cases.test_cross_scope_unlisting_and_partial_restore_keep_company_responsibility,
        cases.test_restore_rejects_new_and_revoked_targets_and_open_cannot_bypass_recovery,
        cases.test_restore_target_cancelled_on_deactivation_stays_cancelled_after_reactivation,
        cases.test_restrictive_actions_work_while_isolated_but_restore_requires_safety,
        cases.test_unlisting_invalidates_pending_versions_and_preserves_all_accepted_originals,
        cases.test_public_restore_requires_fresh_content_check_and_self_review_records_facts,
        cases.test_unlisting_role_vacancy_waits_for_current_department_replacement,
        cases.test_batch_revoke_and_restore_keep_actions_and_original_item_keys,
        cases.test_new_unlisting_cycle_invalidates_old_review_without_losing_retained_pauses,
        cases.test_scope_metadata_is_limited_to_current_management_responsibility,
        cases.test_unlisting_during_processing_rejects_the_late_generation,
    ],
)
def test_native_lifecycle_scenarios(postgres_runtime, scenario):
    scenario(postgres_runtime)


@pytest.mark.parametrize("change", ["policy", "generation", "maintainer"])
def test_native_restore_basis(postgres_runtime, change):
    cases.test_restore_rechecks_current_basis_before_any_scope_change(postgres_runtime, change)


@pytest.mark.parametrize("kind", ["customer_unit", "customer_account"])
def test_native_customer_recovery_cancellation(postgres_runtime, kind):
    cases.test_customer_recovery_cancellation_does_not_revive_on_target_reactivation(
        postgres_runtime, kind
    )


@pytest.mark.parametrize("action_name", ["unlist", "restore", "revoke_scope"])
def test_native_lifecycle_audit_failure(postgres_runtime, monkeypatch, action_name):
    cases.test_lifecycle_audit_failure_rolls_back_effect_and_decision(
        postgres_runtime, monkeypatch, action_name
    )


@pytest.mark.parametrize("action_name", ["unlist", "restore", "revoke_scope"])
def test_native_competing_lifecycle_decisions_commit_once(postgres_runtime, action_name):
    r = postgres_runtime
    owner, da, db, a, _ = cases.setup(r)
    db = roles(
        r,
        db,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    doc, _ = cases.shared(r, owner, da, a)
    if action_name == "restore":
        cases.unlist(r, owner, da, doc)
    req = cases.action(
        r,
        owner,
        doc,
        action_name,
        [] if action_name == "unlist" else [cases.scope("department", a["id"])],
    )
    subjects = [subject(r, actor) for actor in [da, db]]
    results = parallel(
        r,
        lambda i: r.request(
            "POST",
            f"/api/v1/approval-requests/{req['id']}/decisions",
            {
                "decision": "approve" if i == 0 else "reject",
                "reason": "相反决定竞争",
                "target_item_ids": [req["targets"][0]["id"]],
            },
            revision=req["revision"],
            subject=subjects[i],
        ),
    )
    assert sum(result.status_code == 200 for result in results) == 1
    assert all(result.status_code in {200, 404, 409} for result in results)
    with r.factory() as session:
        decision = session.scalar(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(ApprovalDecision)
                .where(ApprovalDecision.request_id == req["id"])
            )
            == 1
        )
        row = session.get(Document, doc["id"])
        grant = session.scalar(select(DocumentGrant))
        if decision.decision == "approve":
            assert row.lifecycle == ("unlisted" if action_name == "unlist" else "available")
            assert (
                grant.state
                == {"unlist": "suspended_unlisted", "restore": "active", "revoke_scope": "revoked"}[
                    action_name
                ]
            )
        else:
            assert row.lifecycle == ("unlisted" if action_name == "restore" else "available")
            assert grant.state == ("suspended_unlisted" if action_name == "restore" else "active")


@pytest.mark.parametrize("change", ["role", "grant", "policy", "department"])
def test_native_restore_rechecks_after_waiting_for_installation_lock(
    postgres_runtime, monkeypatch, change
):
    r = postgres_runtime
    owner, da, _, a, _ = cases.setup(r)
    doc, _ = cases.shared(r, owner, da, a)
    cases.unlist(r, owner, da, doc)
    req = cases.action(r, owner, doc, "restore", [cases.scope("department", a["id"])])
    actor_subject = subject(r, da)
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
            {"decision": "approve", "target_item_ids": [req["targets"][0]["id"]]},
            revision=req["revision"],
            subject=actor_subject,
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
            elif change == "grant":
                grant = blocking.scalar(select(DocumentGrant))
                grant.state, grant.revision = "revoked", grant.revision + 1
            elif change == "policy":
                blocking.get(ProcessingPolicy, doc["id"]).revision += 1
            else:
                department = blocking.get(Department, a["id"])
                department.status, department.revision = "inactive", department.revision + 1
            marker.revision += 1
            blocking.commit()
            response = attempt.result(timeout=15)
        finally:
            blocking.rollback()
    assert response.status_code in {403, 404, 409}, response.text
    with r.factory() as session:
        assert session.get(Document, doc["id"]).lifecycle == "unlisted"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ApprovalDecision)
                .where(ApprovalDecision.request_id == req["id"])
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(DocumentLifecycleEvent)
                .where(DocumentLifecycleEvent.action == "restore")
            )
            == 0
        )
