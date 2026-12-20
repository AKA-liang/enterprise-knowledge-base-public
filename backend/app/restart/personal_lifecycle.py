"""Event-bound isolation and current-scope maintenance handover, with no private review bypass."""

from datetime import timedelta

from sqlalchemy import or_, select

from app.restart import approvals, intake
from app.restart.models import (
    AuditEvent,
    Document,
    DocumentGrant,
    DocumentVersion,
    FileTask,
    IsolationPlan,
    MaintenanceHandover,
    Operation,
    ProcessingRun,
    VersionCandidate,
)


def private_eligible(db, doc):
    return bool(
        doc.origin_kind in {"manual", "web_saved"}
        and doc.personal_owner_id
        and doc.first_shared_at is None
        and not db.scalar(
            select(DocumentGrant.id).where(DocumentGrant.document_id == doc.id).limit(1)
        )
    )


def cancel_document_work(db, doc, op, *, purge=False):
    from app.restart.models import ApprovalRequest

    for req in db.scalars(select(ApprovalRequest).where(ApprovalRequest.document_id == doc.id)):
        for target in approvals.targets(db, req.id):
            if target.state in approvals.PENDING:
                approvals.transition(db, req, target, "cancelled_owner_inactive", op)
    candidates = list(
        db.scalars(select(VersionCandidate).where(VersionCandidate.document_id == doc.id))
    )
    ids = [c.id for c in candidates]
    for c in candidates:
        if c.state in intake.BUSY:
            c.state, c.revision = "withdrawn", c.revision + 1
    version_ids = select(DocumentVersion.id).where(DocumentVersion.document_id == doc.id)
    tasks = list(
        db.scalars(
            select(FileTask).where(
                or_(FileTask.candidate_id.in_(ids), FileTask.version_id.in_(version_ids))
            )
        )
    )
    for job in tasks:
        # Rejected temporary originals still need immediate independent cleanup.
        if job.state not in {"queued", "running"} or (job.phase == "cleanup" and not purge):
            continue
        job.state, job.token = "cancelled", None
        for run in db.scalars(select(ProcessingRun).where(ProcessingRun.task_id == job.id)):
            if run.state in {"queued", "running"}:
                run.state, run.error_code = (
                    "cancelled",
                    "DOCUMENT_PURGED" if purge else "OWNER_INACTIVE",
                )
        old = db.get(Operation, job.operation_id)
        if old and old.state in {"pending", "pending_reconciliation"}:
            old.state, old.phase, old.safe_error = (
                "failed",
                "document_blocked",
                "DOCUMENT_PURGED" if purge else "OWNER_INACTIVE",
            )
            old.revision += 1


def status_changed(db, settings, user, event, op):
    if user.account_kind != "employee" or event is None:
        return
    from app.restart.audit import aware

    if event.action == "enable":
        for plan in db.scalars(
            select(IsolationPlan).where(
                IsolationPlan.owner_id == user.id, IsolationPlan.state == "isolated"
            )
        ):
            doc = db.get(Document, plan.document_id)
            if (
                aware(event.effective_at) < aware(plan.due_at)
                and doc.lifecycle == "private_isolated"
            ):
                plan.state, plan.cancelled_by_event_id = "cancelled", event.id
                doc.lifecycle, doc.revision = plan.prior_lifecycle, doc.revision + 1
                doc.authorization_revision += 1
                event_record(db, op, doc, "personal_isolation.restored", personal=True)
        for handover in db.scalars(
            select(MaintenanceHandover).where(
                MaintenanceHandover.former_maintainer_id == user.id,
                MaintenanceHandover.state == "pending",
            )
        ):
            doc = db.get(Document, handover.document_id)
            if doc.maintainer_id == user.id:
                handover.state = "cancelled"
        return
    for doc in db.scalars(
        select(Document).where(
            (Document.personal_owner_id == user.id) | (Document.maintainer_id == user.id)
        )
    ):
        if doc.lifecycle in {"purging", "purged"}:
            continue
        if doc.personal_owner_id == user.id and private_eligible(db, doc):
            previous = list(
                db.scalars(
                    select(IsolationPlan).where(
                        IsolationPlan.document_id == doc.id, IsolationPlan.state == "isolated"
                    )
                )
            )
            prior = previous[-1].prior_lifecycle if previous else doc.lifecycle
            # Explicit B-11 decision: each actual disable/offboard transition gets
            # a new interval. A repeated same status has no new StatusEvent.
            for old in previous:
                old.state = "superseded"
            db.add(
                IsolationPlan(
                    document_id=doc.id,
                    owner_id=user.id,
                    status_event_id=event.id,
                    effective_at=event.effective_at,
                    due_at=event.effective_at + timedelta(days=90),
                    prior_lifecycle=prior,
                )
            )
            doc.lifecycle = "private_isolated"
            doc.revision += 1
            doc.authorization_revision += 1
            cancel_document_work(db, doc, op)
            event_record(db, op, doc, "personal_isolation.started", personal=True)
        elif doc.maintainer_id == user.id:
            for old in db.scalars(
                select(MaintenanceHandover).where(
                    MaintenanceHandover.document_id == doc.id,
                    MaintenanceHandover.state == "pending",
                )
            ):
                old.state = "superseded"
            db.add(
                MaintenanceHandover(
                    document_id=doc.id, former_maintainer_id=user.id, status_event_id=event.id
                )
            )
            event_record(db, op, doc, "document.handover_required")


def event_record(db, op, doc, action, *, personal=False):
    db.add(
        AuditEvent(
            actor_kind="employee" if op.actor_user_id else "system",
            actor_user_id=op.actor_user_id,
            action=action,
            resource_ref="personal_lifecycle" if personal else "/api/v1/documents/{document_id}",
            target_id=doc.id,
            operation_id=op.id,
            request_id=op.request_id,
            result="applied",
            category="personal_purge" if personal else "document",
        )
    )


def handover_assigned(db, doc):
    for row in db.scalars(
        select(MaintenanceHandover).where(
            MaintenanceHandover.document_id == doc.id, MaintenanceHandover.state == "pending"
        )
    ):
        row.state, row.assigned_to = "assigned", doc.maintainer_id
