"""Authenticated source inbox. Arrival time and content hashes never establish order."""

import base64
import hashlib
import hmac
from datetime import timedelta

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.business import PROVENANCE
from app.restart.business_schemas import SourceAccepted, SyncRunView
from app.restart.commands import begin_command, digest, record_result
from app.restart.file_schemas import FORMATS
from app.restart.file_store import FileStore, checksum, part_reference
from app.restart.models import (
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    FileObject,
    FileTask,
    Installation,
    IntakeAttempt,
    Operation,
    ProcessingPolicy,
    UploadPart,
    VersionCandidate,
    now,
)
from app.restart.source_models import (
    BusinessDocumentLink,
    BusinessObject,
    BusinessProcessingPolicy,
    BusinessType,
    RecordSnapshot,
    SourceConnection,
    SourceIdentity,
    SourceSyncRun,
)


def authenticate(db, connection_id, token):
    row = db.get(SourceConnection, str(connection_id), populate_existing=True)
    candidate = hashlib.sha256((token or "").encode()).hexdigest()
    if (
        not row
        or not row.enabled
        or not token
        or not hmac.compare_digest(candidate, row.credential_digest)
    ):
        raise ApiError(403, "SOURCE_CONNECTION_FORBIDDEN", "A bound source connection is required.")
    return row


def validate_record(db, payload):
    typ = db.scalar(select(BusinessType).where(BusinessType.code == payload.type_code))
    if not typ or payload.raw_fields is None:
        raise ApiError(
            400, "SOURCE_SCHEMA_INVALID", "A registered business type and fields are required."
        )
    if set(payload.raw_fields) - set(typ.field_registry) or set(payload.raw_fields) & PROVENANCE:
        raise ApiError(
            400, "SOURCE_SCHEMA_INVALID", "Only registered original fields are accepted."
        )
    for code, value in payload.raw_fields.items():
        kind = typ.field_registry[code]["type"]
        if value is not None and not (
            kind == "text"
            and isinstance(value, str)
            and len(value) <= 10000
            or kind == "number"
            and type(value) in {int, float}
            or kind == "boolean"
            and type(value) is bool
        ):
            raise ApiError(
                400, "SOURCE_SCHEMA_INVALID", "A source value does not match its registered field."
            )
    for code, ids in payload.document_links.items():
        if (
            code not in typ.field_registry
            or typ.field_registry[code]["type"] != "attachments"
            or len(ids) > 50
        ):
            raise ApiError(
                400, "SOURCE_SCHEMA_INVALID", "Only controlled attachment fields are accepted."
            )
        for identity in ids:
            doc = db.get(Document, str(identity))
            if not doc or doc.origin_kind == "manual" and doc.first_shared_at is None:
                # A connector must not copy private document IDs into shared records.
                raise ApiError(
                    400,
                    "SOURCE_ATTACHMENT_INVALID",
                    "The controlled document reference is unavailable.",
                )
    return typ


def accept(db, settings, payload, token, key, request_id):
    connection = authenticate(db, payload.connection_ref, token)
    op, replay = begin_command(
        db,
        settings,
        actor_id=None,
        actor_key="source:" + connection.id,
        method="POST",
        resource="/api/v1/internal/source-events",
        key=key,
        payload=payload,
        action="source.accept",
        request_id=request_id,
        authorize=lambda: authenticate(db, connection.id, token),
    )
    if replay:
        row = db.get(SourceSyncRun, op.target_id)
        return SourceAccepted(operation_id=row.operation_id, sync_run_id=row.id, state=row.state)
    identity = db.scalar(
        select(SourceIdentity).where(
            SourceIdentity.connection_id == connection.id,
            SourceIdentity.object_kind == payload.object_kind,
            SourceIdentity.external_key == payload.external_key,
        )
    )
    if identity is None:
        identity = SourceIdentity(
            connection_id=connection.id,
            object_kind=payload.object_kind,
            external_key=payload.external_key,
        )
        db.add(identity)
        db.flush()
    fingerprint = digest(settings, payload)
    existing = db.scalar(
        select(SourceSyncRun).where(
            SourceSyncRun.identity_id == identity.id,
            SourceSyncRun.source_version_key == payload.source_version_key,
        )
    )
    if existing:
        if existing.fingerprint != fingerprint:
            raise ApiError(
                409, "SOURCE_VERSION_CONFLICT", "The source version has different content."
            )
        op.target_id, op.state, op.phase = existing.id, "applied", "duplicate"
        record_result(
            db, op, aggregate_kind="source_sync_run", revision=op.revision, result="duplicate"
        )
        db.commit()
        return SourceAccepted(
            operation_id=existing.operation_id, sync_run_id=existing.id, state=existing.state
        )
    order = payload.ordering_evidence
    if order and (
        not connection.ordering_contract or order.contract != connection.ordering_contract
    ):
        raise ApiError(
            400, "SOURCE_ORDER_UNVERIFIED", "The ordering contract does not match this adapter."
        )
    row = SourceSyncRun(
        identity_id=identity.id,
        operation_id=op.id,
        source_version_key=payload.source_version_key,
        fingerprint=fingerprint,
        source_order=order.sequence if order else None,
        source_state=payload.state,
        source_updated_at=payload.source_updated_at,
        payload=payload.model_dump(mode="json"),
    )
    db.add(row)
    db.flush()
    op.target_id, op.state, op.phase = row.id, "pending", "accepted"
    record_result(
        db, op, aggregate_kind="source_sync_run", revision=row.revision, result="accepted"
    )
    db.commit()
    return SourceAccepted(operation_id=op.id, sync_run_id=row.id, state=row.state)


def view(db, row):
    identity = db.get(SourceIdentity, row.identity_id)
    obj = db.scalar(select(BusinessObject).where(BusinessObject.identity_id == identity.id))
    return SyncRunView(
        id=row.id,
        identity_ref=identity.id,
        connection_ref=identity.connection_id,
        operation_id=row.operation_id,
        object_kind=identity.object_kind,
        document_id=identity.document_id,
        object_ref=obj.id if obj else None,
        candidate_id=row.candidate_id,
        version_id=row.version_id,
        source_version_key=row.source_version_key,
        state=row.state,
        safe_error=row.safe_error
        or identity.safe_error
        or db.get(SourceConnection, identity.connection_id).safe_error,
        source_updated_at=row.source_updated_at,
        received_at=row.received_at,
        ready_at=row.ready_at,
        effective_at=row.effective_at,
        last_success_at=identity.last_success_at,
        last_effective_at=identity.last_effective_at,
        revision=row.revision,
    )


def finish(db, row, state, error=None):
    row.state, row.safe_error, row.revision = state, error, row.revision + 1
    op = db.get(Operation, row.operation_id)
    op.state, op.phase, op.safe_error = ("failed" if error else "applied"), state, error
    op.revision += 1
    record_result(db, op, aggregate_kind="source_sync_run", revision=row.revision, result=state)
    db.get(Installation, 1).revision += 1


def unlist_document(db, row, identity, doc):
    from app.restart import lifecycle_reviews, version_reviews

    if doc.lifecycle != "available":
        return
    route, before = version_reviews.route(db, doc), lifecycle_reviews.scope_facts(db, doc)
    for grant in db.scalars(
        select(DocumentGrant).where(
            DocumentGrant.document_id == doc.id, DocumentGrant.state == "active"
        )
    ):
        grant.state, grant.revision = "suspended_unlisted", grant.revision + 1
    doc.lifecycle, doc.revision, doc.authorization_revision = (
        "unlisted",
        doc.revision + 1,
        doc.authorization_revision + 1,
    )
    if doc.current_version_id:
        db.add(
            DocumentLifecycleEvent(
                document_id=doc.id,
                version_id=doc.current_version_id,
                document_revision=doc.revision,
                action="unlist",
                before_scopes=before,
                after_scopes=lifecycle_reviews.scope_facts(db, doc),
                review_route=route[0],
                department_id=route[1],
                operation_id=row.operation_id,
                actor_id=None,
            )
        )
    db.flush()
    lifecycle_reviews.invalidate_after_unlist(db, doc, row, db.get(Operation, row.operation_id))


def initialize_document(db, settings, row, identity, connection, payload):
    from app.restart.business import require_admin
    from app.restart.context import current_context
    from app.restart.models import RoleAssignment, User

    doc = db.get(Document, identity.document_id) if identity.document_id else None
    if doc is None:
        # A source has no personal owner or original uploader. Current stewardship
        # is assigned to an active company knowledge administrator only.
        candidates = list(
            db.scalars(
                select(User)
                .join(RoleAssignment, RoleAssignment.user_id == User.id)
                .where(
                    User.status == "active",
                    RoleAssignment.role == "company_knowledge_admin",
                    RoleAssignment.valid_from <= now(),
                    RoleAssignment.valid_to.is_(None),
                )
                .order_by(User.id)
            )
        )
        if not candidates:
            raise ApiError(
                409, "SOURCE_STEWARD_REQUIRED", "Assign a current company knowledge administrator."
            )
        steward = candidates[0].id
        require_admin(db, current_context(db, steward, "source-intake"))
        doc = Document(origin_kind=connection.source_kind, maintainer_id=steward)
        db.add(doc)
        db.flush()
        db.add(
            ProcessingPolicy(
                document_id=doc.id, external_processing_forbidden=False, changed_by=steward
            )
        )
        identity.document_id = doc.id
    if payload.declared_format not in FORMATS or not payload.filename:
        raise ApiError(400, "SOURCE_SCHEMA_INVALID", "A supported original file is required.")
    try:
        data = base64.b64decode(payload.content_base64 or "", validate=True)
    except ValueError:
        raise ApiError(400, "SOURCE_SCHEMA_INVALID", "The original encoding is invalid.") from None
    if not data or len(data) > settings.upload_max_bytes:
        raise ApiError(413, "UPLOAD_SIZE_LIMIT", "The source original exceeds intake limits.")
    c = VersionCandidate(
        document_id=doc.id, origin="source", state="scanning", submitted_by=doc.maintainer_id
    )
    obj = FileObject(sha256=checksum(data), size=len(data), admission_state="pending")
    db.add_all([c, obj])
    db.flush()
    intake = IntakeAttempt(
        document_id=doc.id,
        candidate_id=c.id,
        object_id=obj.id,
        uploaded_by=doc.maintainer_id,
        title=payload.title or payload.filename,
        filename=payload.filename,
        media_type=FORMATS[payload.declared_format],
        size=len(data),
        sha256=checksum(data),
        part_bytes=settings.upload_part_bytes,
        state="scanning",
    )
    db.add(intake)
    db.flush()
    c.intake_attempt_id, row.candidate_id = intake.id, c.id
    store = FileStore(settings)
    for n, offset in enumerate(range(0, len(data), settings.upload_part_bytes), 1):
        part = data[offset : offset + settings.upload_part_bytes]
        store.write(part_reference(intake.id, n), part)
        db.add(UploadPart(intake_id=intake.id, number=n, sha256=checksum(part), size=len(part)))
    parent = db.get(Operation, row.operation_id)
    file_operation = Operation(
        actor_key="source:" + connection.id,
        actor_user_id=None,
        method="SYSTEM",
        resource_ref="source-file-intake",
        key=row.id,
        command_hash=row.fingerprint,
        action="file.source_intake",
        target_id=c.id,
        request_id=parent.request_id,
        state="pending",
        phase="scanning",
    )
    db.add(file_operation)
    db.flush()
    db.add(FileTask(candidate_id=c.id, operation_id=file_operation.id, phase="scan"))
    row.state, row.attempts = "processing", row.attempts + 1
    # Original bytes now live only in the common managed file store, including
    # upload parts. The event inbox must not retain an extra base64 copy.
    row.payload = {**row.payload, "content_base64": None}


def process_record(db, row, identity, payload):
    typ = validate_record(db, payload)
    obj = db.scalar(select(BusinessObject).where(BusinessObject.identity_id == identity.id))
    if obj is None:
        obj = BusinessObject(type_id=typ.id, identity_id=identity.id)
        db.add(obj)
        db.flush()
        db.add(BusinessProcessingPolicy(object_id=obj.id))
    elif obj.type_id != typ.id:
        raise ApiError(409, "SOURCE_SCHEMA_INVALID", "The object's registered type cannot change.")
    snapshot = RecordSnapshot(object_id=obj.id, run_id=row.id, raw_fields=payload.raw_fields)
    db.add(snapshot)
    db.flush()
    for field, ids in payload.document_links.items():
        for document_id in ids:
            db.add(
                BusinessDocumentLink(
                    snapshot_id=snapshot.id, field_code=field, document_id=str(document_id)
                )
            )
    obj.current_snapshot_id, obj.revision = snapshot.id, obj.revision + 1
    if obj.query_state == "unavailable":
        obj.query_state = "pending_restore"
    row.ready_at, identity.last_success_at = now(), now()
    identity.latest_ready_run_id, identity.safe_error = row.id, None
    if obj.query_state == "available":
        row.effective_at, identity.last_effective_at = now(), now()
    finish(db, row, "effective" if obj.query_state == "available" else "pending_restore")
    row.payload = {**row.payload, "raw_fields": None, "document_links": {}}


def activate_document(db, row, identity, doc, candidate):
    from app.restart.models import DocumentVersion

    version = db.get(DocumentVersion, candidate.version_id)
    doc.current_version_id, doc.current_generation_id, doc.title = (
        version.id,
        candidate.generation_id,
        version.display_title,
    )
    doc.revision += 1
    candidate.state, candidate.revision = "activated", candidate.revision + 1
    row.effective_at, identity.last_effective_at = now(), now()
    finish(db, row, "effective")


def current_ready(db, doc):
    identity = db.scalar(select(SourceIdentity).where(SourceIdentity.document_id == doc.id))
    row = (
        db.get(SourceSyncRun, identity.latest_ready_run_id)
        if identity and identity.latest_ready_run_id
        else None
    )
    return identity, row


def reconcile_document(db, settings, row, identity):
    candidate = db.get(VersionCandidate, row.candidate_id, populate_existing=True)
    if candidate.state in {"blocked", "failed", "rejected", "withdrawn"}:
        row.retry_at = now() + timedelta(seconds=30)
        identity.safe_error = "SOURCE_PROCESSING_FAILED"
        finish(db, row, "retry_wait", "SOURCE_PROCESSING_FAILED")
        return
    if candidate.state not in {"ready", "pending_review", "activated"}:
        return
    if identity.source_state != "active" or row.source_order != identity.latest_order:
        finish(db, row, "superseded")
        return
    row.version_id, row.ready_at = candidate.version_id, now()
    previous = (
        db.get(SourceSyncRun, identity.latest_ready_run_id)
        if identity.latest_ready_run_id
        else None
    )
    if previous and previous.id != row.id and previous.state in {"ready", "pending_review"}:
        old = db.get(VersionCandidate, previous.candidate_id)
        if old:
            old.state = "superseded"
        finish(db, previous, "superseded")
    identity.latest_ready_run_id, identity.last_success_at, identity.safe_error = (
        row.id,
        now(),
        None,
    )
    doc = db.get(Document, identity.document_id)
    doc.revision += 1
    if doc.lifecycle == "unlisted":
        finish(db, row, "pending_restore")
    elif doc.current_version_id and any(
        g.target_kind == "public" for g in documents.live_grants(db, doc.id)
    ):
        finish(db, row, "pending_review")
    else:
        activate_document(db, row, identity, doc, candidate)


def require_ready_candidate(db, doc, candidate_id, version_id):
    identity, row = current_ready(db, doc)
    if (
        not identity
        or identity.source_state != "active"
        or not row
        or row.candidate_id != candidate_id
        or row.version_id != version_id
        or row.state not in {"pending_review", "pending_restore", "ready"}
    ):
        raise ApiError(
            409, "SOURCE_CANDIDATE_SUPERSEDED", "Use the latest ready, valid source version."
        )
    return row


def source_restoration(db, doc, version_id):
    identity, row = current_ready(db, doc)
    if not identity:
        raise ApiError(409, "SOURCE_CANDIDATE_SUPERSEDED", "A current ready source is required.")
    if (
        identity.source_state == "active"
        and row
        and row.state == "effective"
        and row.version_id == version_id
        and doc.current_version_id == version_id
    ):
        return db.get(VersionCandidate, row.candidate_id)
    require_ready_candidate(db, doc, row.candidate_id if row else None, version_id)
    return db.get(VersionCandidate, row.candidate_id)


def retry(db, row):
    if row.state != "retry_wait" or not row.candidate_id:
        raise ApiError(
            409, "SOURCE_NOT_RETRYABLE", "This event has no retryable processing attempt."
        )
    identity = db.get(SourceIdentity, row.identity_id)
    if identity.source_state != "active" or row.source_order != identity.latest_order:
        raise ApiError(409, "SOURCE_EVENT_SUPERSEDED", "The event is no longer current.")
    candidate = db.get(VersionCandidate, row.candidate_id)
    intake = db.get(IntakeAttempt, candidate.intake_attempt_id)
    if intake.state == "rejected":
        raise ApiError(409, "SOURCE_REJECTED", "Rejected originals require a new source version.")
    phase = "processing" if candidate.version_id else "scan"
    candidate.state = "processing" if candidate.version_id else "scanning"
    file_operation = db.scalar(
        select(Operation).where(
            Operation.action == "file.source_intake", Operation.target_id == candidate.id
        )
    )
    if file_operation is None:
        raise ApiError(409, "SOURCE_NOT_RETRYABLE", "The original file operation is required.")
    file_operation.state, file_operation.phase, file_operation.safe_error = "pending", phase, None
    db.add(FileTask(candidate_id=candidate.id, operation_id=file_operation.id, phase=phase))
    row.state, row.safe_error, row.retry_at = "processing", None, None
    row.attempts, row.revision = row.attempts + 1, row.revision + 1


def document_status(db, document_id):
    identity = db.scalar(select(SourceIdentity).where(SourceIdentity.document_id == document_id))
    if not identity:
        return None
    connection = db.get(SourceConnection, identity.connection_id)
    ready = (
        db.get(SourceSyncRun, identity.latest_ready_run_id)
        if identity.latest_ready_run_id
        else None
    )
    return {
        "last_success_at": identity.last_success_at.isoformat()
        if identity.last_success_at
        else None,
        "last_effective_at": identity.last_effective_at.isoformat()
        if identity.last_effective_at
        else None,
        "safe_error": identity.safe_error or connection.safe_error,
        "latest_ready_pending_review": bool(ready and ready.state == "pending_review"),
    }
