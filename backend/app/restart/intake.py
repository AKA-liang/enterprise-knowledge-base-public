"""Manual intake commands; acceptance, processing and activation are separate facts."""

from math import ceil

from sqlalchemy import func, select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.commands import begin_command, check_etag, record_result
from app.restart.context import current_context
from app.restart.file_schemas import FORMATS, CandidateView, UploadView
from app.restart.file_store import FileStore, checksum, object_reference, part_reference
from app.restart.models import (
    Document,
    DocumentVersion,
    FileObject,
    FileTask,
    IntakeAttempt,
    ProcessingPolicy,
    ProcessingRun,
    ScanReceipt,
    UploadPart,
    VersionCandidate,
    VersionSafetyState,
)
from app.restart.service import resource

BUSY = {"uploading", "scanning", "processing", "ready", "pending_review", "failed", "blocked"}


def require_employee(db, actor_id, request_id):
    context = current_context(db, actor_id, request_id)
    if context.kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "An employee account is required.")
    return context


def update_allowed(db, context, doc):
    if doc.origin_kind not in {"manual", "web_saved"}:
        raise ApiError(
            403, "SOURCE_COPY_READ_ONLY", "Maintain source content in its source system."
        )
    if doc.lifecycle != "available" or not (
        context.user_id == doc.maintainer_id or documents.responsible_admin(db, context, doc)
    ):
        documents.unavailable()


def candidate(db, actor_id, candidate_id, request_id):
    context = require_employee(db, actor_id, request_id)
    row = resource(db, VersionCandidate, candidate_id)
    doc = resource(db, Document, row.document_id)
    if not documents.candidate_allowed(db, context, doc, row):
        documents.unavailable()
    return row, doc, context


def attempt(db, candidate_id):
    return db.scalar(select(IntakeAttempt).where(IntakeAttempt.candidate_id == candidate_id))


def upload_view(db, row):
    c = resource(db, VersionCandidate, row.candidate_id)
    return UploadView(
        id=row.id,
        candidate_id=c.id,
        document_id=c.document_id,
        state=row.state,
        size=row.size,
        part_bytes=row.part_bytes,
        candidate_revision=c.revision,
        received_parts=list(
            db.scalars(
                select(UploadPart.number)
                .where(UploadPart.intake_id == row.id)
                .order_by(UploadPart.number)
            )
        ),
    )


def candidate_view(db, row):
    intake = attempt(db, row.id)
    safety = db.get(VersionSafetyState, row.version_id) if row.version_id else None
    receipt = (
        db.scalar(
            select(ScanReceipt)
            .where(ScanReceipt.object_id == intake.object_id)
            .order_by(ScanReceipt.scanned_at.desc())
            .limit(1)
        )
        if intake
        else None
    )
    run = (
        db.scalar(
            select(ProcessingRun)
            .join(FileTask)
            .where(ProcessingRun.version_id == row.version_id)
            .order_by(FileTask.created_at.desc(), ProcessingRun.attempt.desc())
            .limit(1)
        )
        if row.version_id
        else None
    )
    return CandidateView(
        id=row.id,
        document_id=row.document_id,
        upload_id=intake.id if intake else None,
        version_id=row.version_id,
        generation_id=row.generation_id,
        title=intake.title if intake else None,
        state=row.state,
        revision=row.revision,
        scan_state=safety.state if safety else (receipt.result if receipt else "unknown"),
        scan_evidence_kind=receipt.evidence_kind if receipt else None,
        processing_state=run.state if run else None,
        processing_evidence_kind=run.evidence_kind if run else None,
        safe_error=intake.safe_error if intake else None,
        cleanup_state=intake.cleanup_state if intake else "not_needed",
        allowed_actions=(
            ["retry", "withdraw"]
            if row.state == "blocked" or row.state == "ready" and not row.generation_id
            else ["withdraw"]
            if row.state in BUSY
            else ["retry"]
            if intake and intake.cleanup_state == "retry_wait"
            else []
        ),
    )


def start(db, settings, actor_id, request_id, payload, key, match, *, origin_kind="manual"):
    if origin_kind not in {"manual", "web_saved"}:
        raise ValueError("Unsupported internal intake origin.")
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource="/api/v1/uploads",
        key=key,
        payload=payload,
        action="file.upload",
        request_id=request_id,
        authorize=lambda: require_employee(db, actor_id, request_id),
    )
    if replay:
        candidate(db, actor_id, op.target_id, request_id)
        return op
    context = require_employee(db, actor_id, request_id)
    if payload.size > settings.upload_max_bytes:
        raise ApiError(413, "UPLOAD_SIZE_LIMIT", "The file exceeds the configured limit.")
    if payload.document_id:
        doc = resource(db, Document, str(payload.document_id))
        update_allowed(db, context, doc)
    else:
        doc = Document(
            origin_kind=origin_kind,
            personal_owner_id=actor_id,
            original_uploader_id=actor_id,
            maintainer_id=actor_id,
        )
        db.add(doc)
        db.flush()
        db.add(
            ProcessingPolicy(
                document_id=doc.id,
                external_processing_forbidden=payload.initial_processing_policy,
                changed_by=actor_id,
            )
        )
    previous = db.scalar(
        select(VersionCandidate).where(
            VersionCandidate.document_id == doc.id,
            VersionCandidate.origin == "manual",
            VersionCandidate.state.in_(BUSY),
        )
    )
    if previous:
        raise ApiError(
            409,
            "CANDIDATE_IN_PROGRESS",
            "A manual candidate is already in progress.",
            {"candidate_id": previous.id},
        )
    if payload.document_id:
        check_etag(match, doc.revision)
    c = VersionCandidate(
        document_id=doc.id, origin="manual", state="uploading", submitted_by=actor_id
    )
    obj = FileObject(
        storage_ref=None, sha256="0" * 64, size=payload.size, admission_state="pending"
    )
    db.add_all([c, obj])
    db.flush()
    row = IntakeAttempt(
        document_id=doc.id,
        candidate_id=c.id,
        object_id=obj.id,
        uploaded_by=actor_id,
        title=payload.title,
        filename=payload.filename,
        media_type=FORMATS[payload.declared_format],
        size=payload.size,
        part_bytes=settings.upload_part_bytes,
    )
    db.add(row)
    db.flush()
    c.intake_attempt_id = row.id
    doc.revision += 1
    op.target_id, op.state, op.phase = c.id, "applied", "uploading"
    record_result(db, op, aggregate_kind="candidate", revision=c.revision, result="applied")
    db.commit()
    return op


def put_part(db, settings, actor_id, request_id, upload_id, number, payload, data, key):
    def authorize():
        row = resource(db, IntakeAttempt, upload_id)
        candidate(db, actor_id, row.candidate_id, request_id)
        if row.uploaded_by != actor_id:
            documents.unavailable()

    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="PUT",
        resource=f"/api/v1/uploads/{upload_id}/parts/{number}",
        key=key,
        payload=payload,
        action="file.part",
        request_id=request_id,
        authorize=authorize,
    )
    if replay:
        return op
    row = resource(db, IntakeAttempt, upload_id)
    if row.state != "uploading":
        raise ApiError(409, "UPLOAD_NOT_OPEN", "This upload no longer accepts parts.")
    total = ceil(row.size / row.part_bytes)
    expected = min(row.part_bytes, row.size - (number - 1) * row.part_bytes)
    if not 1 <= number <= total or len(data) != expected or checksum(data) != payload.sha256:
        raise ApiError(400, "UPLOAD_CONTENT_MISMATCH", "The part size or checksum does not match.")
    previous = db.get(UploadPart, (row.id, number))
    if previous and previous.sha256 != payload.sha256:
        raise ApiError(409, "UPLOAD_PART_CONFLICT", "An existing part cannot be replaced.")
    FileStore(settings).write(part_reference(row.id, number), data)
    if not previous:
        db.add(UploadPart(intake_id=row.id, number=number, sha256=payload.sha256, size=len(data)))
    c = resource(db, VersionCandidate, row.candidate_id)
    op.target_id, op.state, op.phase = c.id, "applied", "part_stored"
    record_result(db, op, aggregate_kind="candidate", revision=c.revision, result="applied")
    db.commit()
    return op


def cancel_tasks(db, c, error):
    for job in db.scalars(
        select(FileTask).where(
            FileTask.candidate_id == c.id, FileTask.state.in_(["queued", "running"])
        )
    ):
        job.state, job.token = "cancelled", None
        run = db.scalar(
            select(ProcessingRun).where(
                ProcessingRun.task_id == job.id, ProcessingRun.state.in_(["queued", "running"])
            )
        )
        if run and run.state in {"queued", "running"}:
            run.state, run.error_code = "cancelled", error
        from app.restart.models import Operation

        interrupted = db.get(Operation, job.operation_id)
        if interrupted.state == "pending":
            interrupted.state, interrupted.phase = "failed", "withdrawn"
            interrupted.safe_error = error
            interrupted.revision += 1
            record_result(
                db,
                interrupted,
                aggregate_kind="candidate",
                revision=c.revision + 1,
                result="failed",
            )


def change(db, settings, actor_id, request_id, candidate_id, payload, key, match, action):
    route = f"/api/v1/candidates/{candidate_id}/{action}"
    if action == "complete":
        route = f"/api/v1/uploads/{candidate_id}/complete"
        row = resource(db, IntakeAttempt, candidate_id)
        candidate_id = row.candidate_id
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource=route,
        key=key,
        payload=payload,
        action=f"file.{action}",
        request_id=request_id,
        authorize=lambda: candidate(db, actor_id, candidate_id, request_id),
    )
    if replay:
        return op
    c, doc, context = candidate(db, actor_id, candidate_id, request_id)
    row = attempt(db, c.id)
    check_etag(match, c.revision)
    update_allowed(db, context, doc)
    if action == "withdraw":
        if c.state not in BUSY:
            raise ApiError(409, "CANDIDATE_NOT_PENDING", "This candidate cannot be withdrawn.")
        c.state = "withdrawn"
        cancel_tasks(db, c, "CANDIDATE_WITHDRAWN")
        from app.restart.approvals import PENDING, targets, transition
        from app.restart.models import ApprovalRequest

        for req in db.scalars(select(ApprovalRequest).where(ApprovalRequest.candidate_id == c.id)):
            for target in targets(db, req.id):
                if target.state in PENDING:
                    transition(db, req, target, "withdrawn", op)
        if not c.version_id:
            row.state, row.cleanup_state = "withdrawn", "pending"
            db.add(FileTask(candidate_id=c.id, operation_id=op.id, phase="cleanup"))
            op.state, op.phase = "pending", "cleanup"
        else:
            op.state, op.phase = "applied", "withdrawn"
    elif action == "complete":
        if row.uploaded_by != actor_id:
            documents.unavailable()
        if c.state != "uploading" or row.state != "uploading":
            raise ApiError(409, "UPLOAD_NOT_OPEN", "This upload is no longer open.")
        parts = list(db.scalars(select(UploadPart).where(UploadPart.intake_id == row.id)))
        if len(parts) != ceil(row.size / row.part_bytes) or sum(p.size for p in parts) != row.size:
            raise ApiError(409, "UPLOAD_INCOMPLETE", "Upload all parts before completing.")
        row.sha256, row.state, c.state = payload.sha256, "scanning", "scanning"
        db.add(FileTask(candidate_id=c.id, operation_id=op.id, phase="scan"))
        op.state, op.phase = "pending", "scanning"
    else:
        update_allowed(db, context, doc)
        if (
            c.state != "blocked"
            and not (c.state == "ready" and not c.generation_id and payload.stage == "processing")
            and payload.stage != "cleanup"
        ):
            raise ApiError(409, "CANDIDATE_NOT_RETRYABLE", "The candidate is not blocked.")
        phase = payload.stage
        if phase == "cleanup":
            if row.cleanup_state != "retry_wait":
                raise ApiError(409, "CANDIDATE_NOT_RETRYABLE", "No rejected cleanup is pending.")
        elif row.cleanup_state in {"pending", "retry_wait"} or row.state in {
            "rejected",
            "withdrawn",
        }:
            raise ApiError(409, "CANDIDATE_NOT_RETRYABLE", "Only temporary cleanup may be retried.")
        if phase == "processing" and (
            not c.version_id
            or not documents.safe_version(db, settings, db.get(DocumentVersion, c.version_id))
        ):
            raise ApiError(409, "SCAN_REQUIRED", "A current matching scan is required.")
        if phase != "cleanup":
            c.state = "processing" if phase == "processing" else "scanning"
        if phase in {"processing", "scan"}:
            c.generation_id = None
        safety_revision = None
        if phase == "scan" and c.version_id:
            safety = resource(db, VersionSafetyState, c.version_id)
            if safety.state != "isolated":
                safety.state = "unknown"
            safety.latest_receipt_id = None
            safety.revision += 1
            safety_revision = safety.revision
        row.safe_error = None
        db.add(
            FileTask(
                candidate_id=c.id,
                version_id=c.version_id,
                operation_id=op.id,
                phase=phase,
                safety_revision=safety_revision,
            )
        )
        op.state, op.phase = "pending", phase
    c.revision += 1
    op.target_id = c.id
    record_result(
        db,
        op,
        aggregate_kind="candidate",
        revision=c.revision,
        result="accepted" if op.state == "pending" else "applied",
    )
    db.commit()
    return op


def temporary_cleanup(db, settings, row):
    store = FileStore(settings)
    for number in range(1, ceil(row.size / row.part_bytes) + 1):
        store.remove(part_reference(row.id, number))
    if row.state in {"rejected", "withdrawn"}:
        obj = resource(db, FileObject, row.object_id)
        store.remove(object_reference(obj.id))
        obj.storage_ref, obj.admission_state = None, "rejected"
        row.title, row.filename = None, None
    row.cleanup_state = "complete"


def accept_version(db, row, c, receipt):
    obj = resource(db, FileObject, row.object_id)
    obj.storage_ref, obj.sha256, obj.size = object_reference(obj.id), receipt.sha256, receipt.size
    obj.admission_state = "accepted"
    number = (
        db.scalar(
            select(func.max(DocumentVersion.version_number)).where(
                DocumentVersion.document_id == c.document_id
            )
        )
        or 0
    )
    version = DocumentVersion(
        document_id=c.document_id,
        version_number=number + 1,
        object_id=obj.id,
        display_title=row.title,
        original_filename=row.filename,
        media_type=row.media_type,
        created_by=row.uploaded_by,
    )
    if c.origin == "source":
        from app.restart.source_models import SourceSyncRun

        source_run = db.scalar(select(SourceSyncRun).where(SourceSyncRun.candidate_id == c.id))
        version.source_version_key = source_run.source_version_key if source_run else None
    db.add(version)
    db.flush()
    c.version_id = version.id
    db.add(
        VersionSafetyState(
            version_id=version.id,
            state="passed",
            effective_receipt_id=receipt.id,
            latest_receipt_id=receipt.id,
        )
    )
    row.state = "accepted"
    db.flush()
    return version
