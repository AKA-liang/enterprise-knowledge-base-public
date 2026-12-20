"""Private purge intent precedes deletion; every current storage layer is verified."""

import argparse
import re
from datetime import timedelta
from time import sleep
from uuid import uuid4

from sqlalchemy import delete, select

from app.core.errors import ApiError
from app.restart.audit import aware
from app.restart.commands import begin_command, check_etag, digest, record_result
from app.restart.context import current_context
from app.restart.control import FactStore, utc_datetime, verify_current
from app.restart.database import lock_installation
from app.restart.file_store import FileStore, object_reference
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    AuditEvent,
    ContentGrant,
    Document,
    DocumentVersion,
    FileObject,
    IndexGeneration,
    Installation,
    IntakeAttempt,
    IsolationPlan,
    Operation,
    OutboxEvent,
    PersonalPurge,
    PurgeStep,
    UploadPart,
    User,
    VersionSafetyState,
    now,
)
from app.restart.native_profiles import NativeProfileStore
from app.restart.personal_lifecycle import cancel_document_work, private_eligible
from app.restart.purge_schemas import PurgeStepView, PurgeView
from app.restart.worker_runtime import guarded_poll


def row_from_fact(db, fact):
    value = fact["payload"]
    doc = db.get(Document, value["document_id"])
    if doc is None:
        # Older snapshots can predate this document and its owner. Project only
        # the signed purge tombstone, without fabricating content or an account.
        if (
            not {
                "origin_kind",
                "object_ids",
                "intake_ids",
                "document_revision",
                "authorization_revision",
            }
            <= value.keys()
        ):
            raise ApiError(
                503, "PURGE_INVENTORY_INCOMPLETE", "Current purge inventory is required."
            )

        def known(identity):
            user = db.get(User, identity) if identity else None
            return identity if user and user.account_kind == "employee" else None

        doc = Document(
            id=value["document_id"],
            origin_kind=value["origin_kind"],
            personal_owner_id=known(value["owner_id"]),
            original_uploader_id=known(value.get("original_uploader_id")),
            maintainer_id=known(value.get("maintainer_id")),
            lifecycle="purging",
            revision=value["document_revision"],
            authorization_revision=value["authorization_revision"],
        )
        db.add(doc)
        db.flush()
    command = value.get("operation")
    if command and not db.get(Operation, command["id"]):
        command = dict(command)
        if command["actor_user_id"] and not db.get(User, command["actor_user_id"]):
            command["actor_user_id"] = None
        db.add(
            Operation(
                **command, target_id=value["purge_id"], state="pending", phase="runtime_cleanup"
            )
        )
        db.flush()
    row = db.get(PersonalPurge, value["purge_id"])
    if row is None:
        row = PersonalPurge(
            id=value["purge_id"],
            document_id=value["document_id"],
            owner_id=value["owner_id"],
            trigger_kind=value["trigger_kind"],
            trigger_event_id=value.get("trigger_event_id"),
            effective_at=utc_datetime(value["effective_at"]),
            backup_deadline_at=utc_datetime(value["backup_deadline_at"]),
            fact_sequence=fact["sequence"],
        )
        db.add(row)
        db.flush()
    doc = db.get(Document, row.document_id)
    if doc and doc.lifecycle not in {"purging", "purged"}:
        doc.lifecycle = "purging"
        doc.revision += 1
        doc.authorization_revision += 1
    return row


def commit_intent(db, settings, doc, op, *, at=None, event_id=None):
    existing = db.scalar(select(PersonalPurge).where(PersonalPurge.document_id == doc.id))
    if existing:
        return existing
    if not private_eligible(db, doc) or doc.lifecycle in {"purging", "purged"}:
        raise ApiError(
            409, "PRIVATE_PURGE_INELIGIBLE", "Only never-shared personal content is eligible."
        )
    at = utc_datetime(at or now())
    payload = {
        "purge_id": str(uuid4()),
        "document_id": doc.id,
        "owner_id": doc.personal_owner_id,
        "origin_kind": doc.origin_kind,
        "original_uploader_id": doc.original_uploader_id,
        "maintainer_id": doc.maintainer_id,
        "document_revision": doc.revision + 1,
        "authorization_revision": doc.authorization_revision + 1,
        "object_ids": sorted(
            {
                v
                for v in db.scalars(
                    select(DocumentVersion.object_id).where(DocumentVersion.document_id == doc.id)
                )
                if v
            }
            | set(
                db.scalars(
                    select(IntakeAttempt.object_id).where(IntakeAttempt.document_id == doc.id)
                )
            )
        ),
        "intake_ids": list(
            db.scalars(select(IntakeAttempt.id).where(IntakeAttempt.document_id == doc.id))
        ),
        "unregistered_layers": bool(
            db.scalar(
                select(IndexGeneration.id)
                .join(DocumentVersion, IndexGeneration.version_id == DocumentVersion.id)
                .where(
                    DocumentVersion.document_id == doc.id,
                    IndexGeneration.manifest_ref.is_not(None),
                    ~IndexGeneration.manifest_ref.startswith("restart-db-chunks:v1:"),
                )
                .limit(1)
            )
        ),
        "version_ids": list(
            db.scalars(select(DocumentVersion.id).where(DocumentVersion.document_id == doc.id))
        ),
        "trigger_kind": "isolation_expired" if event_id else "owner_request",
        "trigger_event_id": event_id,
        "effective_at": at.isoformat(),
        "backup_deadline_at": (at + timedelta(days=30)).isoformat(),
        "operation": {
            name: getattr(op, name)
            for name in (
                "id",
                "actor_key",
                "actor_user_id",
                "method",
                "resource_ref",
                "key",
                "command_hash",
                "action",
                "request_id",
            )
        },
    }
    head, _ = verify_current(db, settings)
    fact = FactStore(settings).append("purge", payload, expected=head)
    marker = db.get(Installation, 1)
    marker.control_sequence, marker.control_digest = fact["sequence"], fact["digest"]
    marker.revision += 1
    row = row_from_fact(db, fact)
    cancel_document_work(db, doc, op, purge=True)
    for plan in db.scalars(
        select(IsolationPlan).where(
            IsolationPlan.document_id == doc.id, IsolationPlan.state == "isolated"
        )
    ):
        plan.state = "purge_committed"
    db.add(
        AuditEvent(
            actor_kind="employee" if op.actor_user_id else "system",
            actor_user_id=op.actor_user_id,
            action="personal_purge.committed",
            category="personal_purge",
            resource_ref="personal_purge",
            target_id=row.id,
            operation_id=op.id,
            request_id=op.request_id,
            result="pending",
        )
    )
    return row


def request_purge(db, settings, actor_id, request_id, doc_id, payload, key, match):
    def authorize():
        context = current_context(db, actor_id, request_id)
        doc = db.get(Document, doc_id, populate_existing=True)
        if not doc or context.kind != "employee" or doc.personal_owner_id != actor_id:
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
        if not private_eligible(db, doc):
            raise ApiError(
                409, "PRIVATE_PURGE_INELIGIBLE", "Only never-shared personal content is eligible."
            )

    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource=f"/api/v1/documents/{doc_id}/private-purge",
        key=key,
        payload=payload,
        action="personal_purge.request",
        request_id=request_id,
        authorize=authorize,
    )
    if replay:
        return op
    doc = db.get(Document, doc_id)
    check_etag(match, doc.revision)
    plan = db.scalar(
        select(IsolationPlan).where(
            IsolationPlan.document_id == doc.id, IsolationPlan.state == "isolated"
        )
    )
    expired = plan and aware(plan.due_at) <= now()
    row = commit_intent(
        db,
        settings,
        doc,
        op,
        at=plan.due_at if expired else None,
        event_id=plan.status_event_id if expired else None,
    )
    op.target_id, op.state, op.phase = row.id, "pending", "runtime_cleanup"
    record_result(db, op, aggregate_kind="personal_purge", revision=row.revision, result="accepted")
    db.commit()
    return op


def allowed(db, context, row):
    return (
        context.has_role("system_admin")
        or context.kind == "employee"
        and context.user_id == row.owner_id
    )


def view(db, row):
    complete = row.runtime_state == "complete" and row.backup_state == "complete"
    return PurgeView(
        id=row.id,
        document_id=row.document_id,
        trigger_kind=row.trigger_kind,
        trigger_event_id=row.trigger_event_id,
        effective_at=row.effective_at,
        backup_deadline_at=row.backup_deadline_at,
        runtime_state=row.runtime_state,
        backup_state=row.backup_state,
        complete=complete,
        overdue=row.backup_state == "overdue"
        or (row.backup_state != "complete" and now() >= aware(row.backup_deadline_at)),
        retryable=not complete,
        revision=row.revision,
        attempt=row.attempt,
        safe_error=row.safe_error,
        completed_at=row.completed_at,
        steps=[
            PurgeStepView.model_validate(s, from_attributes=True)
            for s in db.scalars(
                select(PurgeStep).where(PurgeStep.purge_id == row.id).order_by(PurgeStep.id)
            )
        ],
    )


def step(db, row, layer, identity):
    result = db.scalar(
        select(PurgeStep).where(
            PurgeStep.purge_id == row.id,
            PurgeStep.layer == layer,
            PurgeStep.resource_id == identity,
        )
    )
    if result is None:
        result = PurgeStep(purge_id=row.id, layer=layer, resource_id=identity)
        db.add(result)
        db.flush()
    return result


def verify_step(row):
    row.state, row.safe_error, row.evidence_id, row.verified_at = (
        "complete",
        None,
        str(uuid4()),
        now(),
    )


def clear_runtime(db, settings, row):
    from app.restart.agent_cache import purge_document

    purge_document(db, settings, row.document_id)
    _, facts = FactStore(settings).read()
    directive = next(
        (
            f["payload"]
            for f in facts
            if f["sequence"] == row.fact_sequence
            and f["kind"] == "purge"
            and f["payload"]["purge_id"] == row.id
        ),
        None,
    )
    if directive is None:
        raise ApiError(503, "CONTROL_FACTS_UNAVAILABLE", "The original purge fact is required.")
    doc = db.get(Document, row.document_id)
    versions = list(
        db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == doc.id))
    )
    version_ids = [v.id for v in versions]
    version_ids = list(set(version_ids) | set(directive.get("version_ids", [])))
    attempts = list(db.scalars(select(IntakeAttempt).where(IntakeAttempt.document_id == doc.id)))
    object_ids = {v.object_id for v in versions if v.object_id} | {a.object_id for a in attempts}
    object_ids |= set(directive.get("object_ids", []))
    object_ids |= set(
        db.scalars(
            select(PurgeStep.resource_id).where(
                PurgeStep.purge_id == row.id, PurgeStep.layer == "originals"
            )
        )
    )
    store = FileStore(settings)
    for identity in sorted(object_ids):
        receipt = step(db, row, "originals", identity)
        receipt.attempt += 1
        obj = db.get(FileObject, identity)
        refs = {object_reference(identity)} | (
            {obj.storage_ref} if obj and obj.storage_ref else set()
        )
        for ref in refs:
            store.remove(ref)
        if any(store.path(ref).exists() for ref in refs):
            raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Managed originals remain.")
        if obj:
            obj.storage_ref, obj.purged_at = None, now()
        verify_step(receipt)
    intake_ids = {a.id for a in attempts} | set(directive.get("intake_ids", []))
    for identity in intake_ids:
        attempt = db.get(IntakeAttempt, identity)
        receipt = step(db, row, "intake", identity)
        receipt.attempt += 1
        directory = store.path(f"intakes/{identity}")
        if directory.exists():
            for path in directory.iterdir():
                if not re.fullmatch(r"[1-9][0-9]*\.part", path.name):
                    raise ApiError(
                        503,
                        "PURGE_INVENTORY_INCOMPLETE",
                        "Managed intake inventory needs reconciliation.",
                    )
                store.remove(f"intakes/{identity}/{path.name}")
            if any(directory.iterdir()):
                raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Managed intake content remains.")
        db.execute(delete(UploadPart).where(UploadPart.intake_id == identity))
        if attempt:
            attempt.title, attempt.filename, attempt.sha256 = None, None, None
            attempt.state, attempt.cleanup_state = "withdrawn", "complete"
        verify_step(receipt)
    metadata = step(db, row, "metadata", doc.id)
    metadata.attempt += 1
    if directive.get("unregistered_layers"):
        raise ApiError(503, "PURGE_LAYER_UNAVAILABLE", "A registered content layer is required.")
    for generation in db.scalars(
        select(IndexGeneration).where(IndexGeneration.version_id.in_(version_ids))
    ):
        if generation.manifest_ref and not generation.manifest_ref.startswith(
            "restart-db-chunks:v1:"
        ):
            # C must register and verify its real parser/index layers. Unknown
            # manifests cannot be silently treated as an empty cleanup adapter.
            raise ApiError(
                503, "PURGE_LAYER_UNAVAILABLE", "A registered content layer is required."
            )
        generation.state = "retired"
    from app.restart.knowledge import clear_document_content, verify_cleared

    clear_document_content(db, doc.id, version_ids)
    NativeProfileStore(settings).clear(version_ids)
    for version_id in version_ids:
        directory = store.path(f"processing/{version_id}")
        if directory.exists():
            for path in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                reference = path.relative_to(store.root).as_posix()
                checked = store.path(reference)
                if checked.is_file():
                    store.remove(reference)
                elif checked.is_dir():
                    checked.rmdir()
            directory.rmdir()
    db.flush()
    verify_cleared(db, doc.id, version_ids)
    for version in versions:
        version.object_id = None
        version.display_title, version.original_filename, version.source_version_key = (
            None,
            None,
            None,
        )
        safety = db.get(VersionSafetyState, version.id)
        if safety:
            safety.state, safety.effective_receipt_id, safety.latest_receipt_id = (
                "purged",
                None,
                None,
            )
            safety.revision += 1
    for req in db.scalars(select(ApprovalRequest).where(ApprovalRequest.document_id == doc.id)):
        req.basis = {"purged": True}
        for decision in db.scalars(
            select(ApprovalDecision).where(ApprovalDecision.request_id == req.id)
        ):
            decision.reason = None
    db.execute(delete(ContentGrant).where(ContentGrant.document_id == doc.id))
    doc.current_generation_id, doc.current_version_id, doc.title = None, None, None
    doc.lifecycle, doc.revision = "purged", doc.revision + 1
    doc.authorization_revision += 1
    verify_step(metadata)
    row.runtime_state, row.safe_error = "complete", None
    if any(v.display_title or v.original_filename for v in versions) or doc.title:
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Private metadata remains.")


def verify_runtime(db, settings, row):
    """Recheck current bytes; an earlier completion receipt alone is insufficient."""
    doc = db.get(Document, row.document_id)
    from app.restart.agent_cache import verify_document

    verify_document(db, settings, row.document_id)
    store = FileStore(settings)
    remaining = (
        doc.lifecycle != "purged"
        or doc.title
        or doc.current_version_id
        or doc.current_generation_id
    )
    version_ids = list(
        db.scalars(select(DocumentVersion.id).where(DocumentVersion.document_id == doc.id))
    )
    from app.restart.knowledge import verify_cleared

    verify_cleared(db, doc.id, version_ids)
    remaining = remaining or bool(NativeProfileStore(settings).owned(version_ids))
    remaining = remaining or any(
        store.path(f"processing/{identity}").exists()
        and any(store.path(f"processing/{identity}").rglob("*"))
        for identity in version_ids
    )
    for version in db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == doc.id)):
        remaining = (
            remaining
            or version.object_id
            or version.display_title
            or version.original_filename
            or version.source_version_key
        )
    for identity in db.scalars(
        select(PurgeStep.resource_id).where(
            PurgeStep.purge_id == row.id, PurgeStep.layer == "originals"
        )
    ):
        obj = db.get(FileObject, identity)
        remaining = (
            remaining
            or store.path(object_reference(identity)).exists()
            or (obj and obj.storage_ref)
        )
    for attempt in db.scalars(select(IntakeAttempt).where(IntakeAttempt.document_id == doc.id)):
        directory = store.path(f"intakes/{attempt.id}")
        remaining = (
            remaining
            or attempt.title
            or attempt.filename
            or (directory.exists() and any(directory.iterdir()))
        )
    for identity in db.scalars(
        select(PurgeStep.resource_id).where(
            PurgeStep.purge_id == row.id, PurgeStep.layer == "intake"
        )
    ):
        directory = store.path(f"intakes/{identity}")
        remaining = remaining or (directory.exists() and any(directory.iterdir()))
    if remaining:
        raise ApiError(
            503, "PURGE_VERIFICATION_FAILED", "Current managed content requires cleanup."
        )


def ensure_purge_operation(db, row):
    op = db.scalar(
        select(Operation).where(
            Operation.target_id == row.id, Operation.action.like("personal_purge.%")
        )
    )
    if op is None:
        # A durable independent intent may outlive its interrupted DB command.
        op = Operation(
            actor_key="system:personal-purge",
            method="REPLAY",
            resource_ref="personal_purge",
            key=row.id,
            command_hash="0" * 64,
            action="personal_purge.replay",
            request_id=str(uuid4()),
            state="pending",
            phase="runtime_cleanup",
            target_id=row.id,
        )
        db.add(op)
        db.flush()
    return op


def emit_purge_event(db, row, op):
    existing = db.scalar(
        select(OutboxEvent.id).where(
            OutboxEvent.aggregate_kind == "document",
            OutboxEvent.aggregate_id == row.document_id,
            OutboxEvent.event_type == "document.purged.applied",
        )
    )
    if not existing:
        db.add(
            OutboxEvent(
                aggregate_kind="document",
                aggregate_id=row.document_id,
                aggregate_revision=db.get(Document, row.document_id).revision,
                event_type="document.purged.applied",
                operation_id=op.id,
                payload={"resource_id": row.document_id},
            )
        )


def run_purge(factory, settings, identity):
    with factory.begin() as db:
        marker = lock_installation(db)
        verify_current(db, settings)
        row = db.get(PersonalPurge, identity)
        if row is None:
            return
        ensure_purge_operation(db, row)
        row.attempt += 1
        row.revision += 1
        marker.revision += 1
        if row.runtime_state == "complete":
            try:
                verify_runtime(db, settings, row)
            except (ApiError, OSError):
                row.runtime_state = "pending"
        if row.runtime_state != "complete":
            row.runtime_state = "purging"
            try:
                clear_runtime(db, settings, row)
            except (ApiError, OSError) as exc:
                row.runtime_state, row.safe_error = (
                    "intervention_required"
                    if isinstance(exc, ApiError)
                    and exc.code in {"PURGE_LAYER_UNAVAILABLE", "PURGE_INVENTORY_INCOMPLETE"}
                    else "retry_wait",
                    exc.code if isinstance(exc, ApiError) else "PURGE_STORAGE_UNAVAILABLE",
                )
                for receipt in db.scalars(select(PurgeStep).where(PurgeStep.purge_id == row.id)):
                    if receipt.state != "complete":
                        receipt.state, receipt.safe_error = "retry_wait", row.safe_error
        from app.restart.backups import assess_purge

        try:
            assess_purge(db, settings, row)
        except (ApiError, OSError) as exc:
            row.backup_state = "overdue" if now() >= aware(row.backup_deadline_at) else "unassessed"
            row.safe_error = exc.code if isinstance(exc, ApiError) else "BACKUP_STORAGE_UNAVAILABLE"
        complete = row.runtime_state == "complete" and row.backup_state == "complete"
        row.completed_at = now() if complete else None
        for op in db.scalars(select(Operation).where(Operation.target_id == row.id)):
            if op.action.startswith("personal_purge."):
                op.state = "applied" if complete else "pending"
                op.phase = (
                    "complete"
                    if complete
                    else "runtime_cleanup"
                    if row.runtime_state != "complete"
                    else "backup_cleanup"
                )
                op.safe_error, op.revision = row.safe_error, op.revision + 1
        db.add(
            AuditEvent(
                actor_kind="system",
                action="personal_purge.attempt",
                category="personal_purge",
                resource_ref="personal_purge",
                target_id=row.id,
                request_id=str(uuid4()),
                result="complete" if complete else "pending",
                safe_error=row.safe_error,
            )
        )
        if row.runtime_state == "complete":
            emit_purge_event(db, row, ensure_purge_operation(db, row))


def run_one(factory, settings):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        from app.restart.backups import assess_purge

        for completed in db.scalars(
            select(PersonalPurge).where(
                PersonalPurge.runtime_state == "complete", PersonalPurge.backup_state == "complete"
            )
        ):
            backup_was_complete = completed.backup_state == "complete"
            runtime_reopened = False
            try:
                verify_runtime(db, settings, completed)
            except (ApiError, OSError):
                completed.runtime_state, completed.safe_error = (
                    "pending",
                    "PURGE_VERIFICATION_FAILED",
                )
                runtime_reopened = True
            try:
                assess_purge(db, settings, completed)
            except (ApiError, OSError):
                completed.backup_state = (
                    "overdue" if now() >= aware(completed.backup_deadline_at) else "unassessed"
                )
                completed.safe_error = "BACKUP_INVENTORY_INCOMPLETE"
            if runtime_reopened or (backup_was_complete and completed.backup_state != "complete"):
                completed.completed_at = None
                db.add(
                    AuditEvent(
                        actor_kind="system",
                        action="personal_purge.completion_reopened",
                        category="personal_purge",
                        resource_ref="personal_purge",
                        target_id=completed.id,
                        request_id=str(uuid4()),
                        result="pending",
                        safe_error=completed.safe_error,
                    )
                )
        due = db.scalar(
            select(IsolationPlan)
            .where(IsolationPlan.state == "isolated", IsolationPlan.due_at <= now())
            .order_by(IsolationPlan.due_at)
            .limit(1)
        )
        if due:
            doc = db.get(Document, due.document_id)
            if doc.lifecycle != "private_isolated" or not private_eligible(db, doc):
                due.state = "ineligible"
                return True
            op = Operation(
                actor_key="system:personal-purge",
                method="WORKER",
                resource_ref="isolation_expiry",
                key=due.id,
                command_hash=digest(settings, {"plan_id": due.id}),
                action="personal_purge.expiry",
                request_id=str(uuid4()),
                state="pending",
                phase="runtime_cleanup",
            )
            db.add(op)
            db.flush()
            row = commit_intent(db, settings, doc, op, at=due.due_at, event_id=due.status_event_id)
            op.target_id = row.id
        else:
            db.flush()  # Include completions reopened by the physical inventory check above.
            row = db.scalar(
                select(PersonalPurge)
                .where(
                    (PersonalPurge.runtime_state != "complete")
                    | (PersonalPurge.backup_state != "complete")
                )
                .order_by(
                    PersonalPurge.attempt,
                    PersonalPurge.runtime_state == "complete",
                    PersonalPurge.effective_at,
                )
                .limit(1)
            )
        if row is None:
            return False
        identity = row.id
    run_purge(factory, settings, identity)
    return True


def main():
    from app.restart.config import RestartSettings
    from app.restart.database import create_database, sessions, verify_database

    parser = argparse.ArgumentParser(
        description="Current-layer private purge and backup expiry worker."
    )
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    try:
        while True:
            guarded_poll(run_one, sessions(engine), settings, once=args.once)
            if args.once:
                break
            sleep(30)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
