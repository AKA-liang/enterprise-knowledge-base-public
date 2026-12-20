from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import test_version_reviews as cases
from domain_fixtures import subject
from sqlalchemy import func, select
from test_document_permissions import roles
from test_postgres import parallel

from app.restart import database
from app.restart.database import lock_installation
from app.restart.models import (
    ApprovalDecision,
    Document,
    DocumentGrant,
    RoleAssignment,
    VersionCandidate,
    now,
)

pytestmark = pytest.mark.acceptance(
    "WF02", "WF04", "WF05", "WF06", "WF10", "WF11", "FMT06", "INV01", "INV02", "INV05"
)


@pytest.mark.parametrize(
    "scenario",
    [
        cases.test_single_department_activation_keeps_old_until_atomic_decision,
        cases.test_multiple_scopes_company_review_replaces_one_shared_pointer,
        cases.test_rejection_releases_candidate_reapply_same_version_and_no_overwrite,
        cases.test_waiting_activation_binds_completed_generation_and_withdraw_stops_late_job,
        cases.test_zero_live_scopes_requires_company_review_without_new_grants,
        cases.test_private_safety_recovery_direct_and_old_receipt_rejected,
        cases.test_shared_safety_recovery_requires_current_review_and_preserves_unlisted,
        cases.test_recovery_stale_receipt_and_real_evidence_required_outside_test,
        cases.test_recovery_of_historical_version_does_not_switch_current_pointer,
        cases.test_current_maintainer_does_not_gain_old_activated_original,
        cases.test_public_version_requires_content_check_and_maintainer_self_review,
        cases.test_late_passed_scan_cannot_replace_new_infection_fact,
        cases.test_changed_bytes_cannot_be_activated_with_old_scan,
        cases.test_private_recovery_requires_actual_owner_even_if_maintainer_changes,
        cases.test_failed_rescan_invalidates_earlier_pass_for_recovery,
        cases.test_safety_loss_during_private_processing_prevents_activation,
    ],
)
def test_native_version_scenarios(postgres_runtime, scenario):
    scenario(postgres_runtime)


def test_native_competing_version_decisions_only_one_pointer_commit(postgres_runtime):
    r = postgres_runtime
    owner, da, db, a, _ = cases.setup(r)
    db = roles(
        r,
        db,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    doc, old = cases.shared(r, owner, da, a)
    _, new = cases.upload_next(r, owner, doc)
    req = cases.activation(r, owner, doc, new)
    results = parallel(
        r,
        lambda i: r.request(
            "POST",
            f"/api/v1/approval-requests/{req['id']}/decisions",
            {
                "target_item_ids": [req["targets"][0]["id"]],
                "decision": "approve" if i == 0 else "reject",
                "reason": "并发决定",
            },
            revision=req["revision"],
            subject=subject(r, [da, db][i]),
        ),
    )
    assert sum(s.status_code == 200 for s in results) == 1
    assert all(s.status_code in {200, 404, 409} for s in results)
    with r.factory() as session:
        decisions = list(
            session.scalars(
                select(ApprovalDecision).where(ApprovalDecision.request_id == req["id"])
            )
        )
        assert len(decisions) == 1
        row = session.get(Document, doc["id"])
        assert row.current_version_id == (
            new["version_id"] if decisions[0].decision == "approve" else old["version_id"]
        )


@pytest.mark.parametrize("change", ["role", "candidate", "scope"])
def test_native_version_decision_rechecks_after_lock(postgres_runtime, monkeypatch, change):
    r = postgres_runtime
    owner, da, _, a, _ = cases.setup(r)
    doc, old = cases.shared(r, owner, da, a)
    _, new = cases.upload_next(r, owner, doc)
    req = cases.activation(r, owner, doc, new)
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
            {"target_item_ids": [req["targets"][0]["id"]], "decision": "approve"},
            revision=req["revision"],
            subject=actor_subject,
        )
        assert entered.wait(timeout=5)
        if change == "role":
            blocking.scalar(
                select(RoleAssignment).where(
                    RoleAssignment.user_id == da["id"], RoleAssignment.valid_to.is_(None)
                )
            ).valid_to = now()
        elif change == "candidate":
            blocking.get(VersionCandidate, new["id"]).state = "withdrawn"
        else:
            blocking.scalar(
                select(DocumentGrant).where(DocumentGrant.document_id == doc["id"])
            ).revision += 1
        marker.revision += 1
        blocking.commit()
        response = attempt.result(timeout=15)
    assert response.status_code in {403, 404, 409}, response.text
    with r.factory() as session:
        assert session.get(Document, doc["id"]).current_version_id == old["version_id"]
        assert (
            session.scalar(
                select(func.count())
                .select_from(ApprovalDecision)
                .where(ApprovalDecision.request_id == req["id"])
            )
            == 0
        )


def test_native_activation_audit_failure_rollback(postgres_runtime, monkeypatch):
    cases.test_activation_audit_failure_rolls_back_pointer_candidate_and_decision(
        postgres_runtime, monkeypatch
    )


def test_native_recovery_audit_failure_rollback(postgres_runtime, monkeypatch):
    cases.test_recovery_audit_failure_keeps_isolation(postgres_runtime, monkeypatch)
