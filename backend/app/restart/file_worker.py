"""Durable DB tasks with leased attempts. Late results cannot reclaim a withdrawn candidate."""

import argparse
import json
from datetime import timedelta
from time import sleep
from uuid import uuid4

from sqlalchemy import or_, select

from app.core.errors import ApiError
from app.restart import documents, intake
from app.restart.audit import aware
from app.restart.commands import record_result
from app.restart.config import RestartSettings
from app.restart.control import verify_current
from app.restart.database import create_database, lock_installation, sessions, verify_database
from app.restart.file_adapters import ScanOutcome, UnavailableProcessor, scanner_for
from app.restart.file_store import FileStore, checksum, object_reference, part_reference
from app.restart.models import (
    AuditEvent,
    Document,
    DocumentVersion,
    FileObject,
    FileTask,
    IndexGeneration,
    Installation,
    Operation,
    ParsedChunk,
    ProcessingPolicy,
    ProcessingRun,
    ScanReceipt,
    User,
    VersionCandidate,
    VersionSafetyState,
    now,
)
from app.restart.worker_runtime import guarded_poll


def claim(factory, settings):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        job = db.scalar(
            select(FileTask)
            .where(
                or_(
                    (FileTask.state == "queued") & (FileTask.available_at <= now()),
                    (FileTask.state == "running") & (FileTask.lease_until <= now()),
                )
            )
            .order_by(FileTask.created_at)
            .limit(1)
        )
        if job is None:
            return None
        for previous in db.scalars(
            select(ProcessingRun).where(
                ProcessingRun.task_id == job.id, ProcessingRun.state == "running"
            )
        ):
            previous.state, previous.error_code = "cancelled", "TASK_LEASE_EXPIRED"
        job.state, job.token = "running", str(uuid4())
        job.attempt += 1
        job.lease_until = now() + timedelta(seconds=settings.file_job_lease_seconds)
        return job.id, job.token


def current_job(db, identity):
    job = db.get(FileTask, identity[0], populate_existing=True)
    return (
        job
        if job
        and job.state == "running"
        and job.token == identity[1]
        and aware(job.lease_until) > now()
        else None
    )


def policy(db, doc, adapter, filename=None):
    row = db.get(ProcessingPolicy, doc.id, populate_existing=True)
    if row is None:
        raise ApiError(409, "PROCESSING_POLICY_CHANGED", "The processing policy is unavailable.")
    restricted = (
        adapter.restricted_for(filename)
        if hasattr(adapter, "restricted_for")
        else adapter.restricted
    )
    if row.external_processing_forbidden and not restricted:
        raise ApiError(
            403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible processing service is available."
        )
    return row.revision


def active_candidate(db, c, doc):
    from app.restart.source_models import SourceIdentity

    source_active = c.origin == "source" and db.scalar(
        select(SourceIdentity.id).where(
            SourceIdentity.document_id == doc.id, SourceIdentity.source_state == "active"
        )
    )
    if c.state not in intake.BUSY or (
        doc.lifecycle != "available" and not (source_active and doc.lifecycle == "unlisted")
    ):
        raise ApiError(409, "CANDIDATE_CANCELLED", "The candidate is no longer eligible.")
    user = db.get(User, doc.maintainer_id, populate_existing=True) if doc.maintainer_id else None
    if user is None or user.status != "active":
        raise ApiError(409, "OWNER_INACTIVE", "The current maintainer is inactive.")


def finish(db, job, c, *, error=None, phase=None):
    job.state, job.token = "complete", None
    op = db.get(Operation, job.operation_id)
    op.state, op.phase, op.safe_error = "failed" if error else "applied", phase or job.phase, error
    op.revision += 1
    if c:
        c.revision += 1
        row = intake.attempt(db, c.id)
        row.safe_error = error
        if error and c.state in intake.BUSY:
            c.state = "blocked"
    db.get(Installation, 1).revision += 1
    record_result(
        db,
        op,
        aggregate_kind="candidate" if c else "version_safety",
        revision=c.revision if c else op.revision,
        result="failed" if error else "applied",
    )


def prepare(factory, settings, identity, scanner, processor):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        job = current_job(db, identity)
        if job is None:
            return None
        c = db.get(VersionCandidate, job.candidate_id) if job.candidate_id else None
        try:
            if job.phase == "cleanup":
                row = intake.attempt(db, c.id)
                intake.temporary_cleanup(db, settings, row)
                if row.state == "rejected":
                    c.state = "rejected"
                rejection = (
                    row.state == "rejected"
                    and db.get(Operation, job.operation_id).action == "file.complete"
                )
                finish(
                    db,
                    job,
                    c,
                    phase="temporary_cleaned"
                    if row.state == "accepted"
                    else "withdrawn"
                    if c.state == "withdrawn"
                    else "rejected_cleaned",
                    error="REJECTED_INFECTED" if rejection else None,
                )
                return None
            version = (
                db.get(DocumentVersion, c.version_id if c else job.version_id)
                if (not c or c.version_id)
                else None
            )
            doc = db.get(Document, c.document_id if c else version.document_id)
            if doc.lifecycle in {"private_isolated", "purging", "purged"}:
                raise ApiError(409, "DOCUMENT_UNAVAILABLE", "The document is blocked.")
            if c:
                active_candidate(db, c, doc)
            if version and job.phase == "scan":
                safety = db.get(VersionSafetyState, version.id, populate_existing=True)
                if job.safety_revision is None:
                    job.safety_revision = safety.revision
                if job.safety_revision != safety.revision:
                    raise ApiError(
                        409, "SCAN_BASIS_CHANGED", "A newer safety action superseded this scan."
                    )
                safety.latest_receipt_id = None
            adapter = processor if job.phase == "processing" else scanner
            revision = policy(db, doc, adapter, version.original_filename if version else None)
            if getattr(adapter, "evidence_kind", None) == "test" and settings.environment != "test":
                raise ApiError(503, "TEST_ADAPTER_FORBIDDEN", "Test processing is forbidden here.")
            store = FileStore(settings)
            if c and not version:
                row = intake.attempt(db, c.id)
                pieces = []
                for number in range(1, (row.size + row.part_bytes - 1) // row.part_bytes + 1):
                    from app.restart.models import UploadPart

                    part = db.get(UploadPart, (row.id, number))
                    data = store.read(part_reference(row.id, number))
                    if part is None or len(data) != part.size or checksum(data) != part.sha256:
                        raise ApiError(409, "UPLOAD_CONTENT_MISMATCH", "An uploaded part changed.")
                    pieces.append(data)
                data = b"".join(pieces)
                if len(data) != row.size or checksum(data) != row.sha256:
                    raise ApiError(
                        409, "UPLOAD_CONTENT_MISMATCH", "The complete file checksum differs."
                    )
                reference = object_reference(row.object_id)
                if store.path(reference).exists() and store.read(reference) != data:
                    store.remove(reference)
                store.write(reference, data)
            else:
                obj = db.get(FileObject, version.object_id)
                if (
                    obj is None
                    or not obj.storage_ref
                    or obj.purged_at
                    or obj.admission_state != "accepted"
                ):
                    raise ApiError(409, "OBJECT_UNAVAILABLE", "The original is unavailable.")
                reference = obj.storage_ref
                data = store.read(reference)
                if checksum(data) != obj.sha256 or len(data) != obj.size:
                    raise ApiError(
                        409, "OBJECT_CONTENT_MISMATCH", "Accepted original content changed."
                    )
                if job.phase == "processing" and not documents.safe_version(db, settings, version):
                    raise ApiError(409, "SCAN_REQUIRED", "A current scan is required.")
            if job.phase == "processing":
                run = db.scalar(
                    select(ProcessingRun).where(
                        ProcessingRun.task_id == job.id, ProcessingRun.attempt == job.attempt
                    )
                )
                if run is None:
                    run = ProcessingRun(
                        version_id=version.id,
                        task_id=job.id,
                        parser_profile=processor.profile,
                        evidence_kind=processor.evidence_kind,
                        state="running",
                        attempt=job.attempt,
                        policy_revision=revision,
                    )
                    db.add(run)
                else:
                    run.state, run.attempt, run.policy_revision = "running", job.attempt, revision
            return data, reference, revision
        except ApiError as exc:
            if job.phase == "cleanup":
                row.cleanup_state = "retry_wait"
            finish(db, job, c, error=exc.code)
            return None


def run_one(factory, settings, *, scanner=None, processor=None, after_claim=None):
    from app.restart.parsing import (
        NativeProcessor,
        ParseLimited,
        ParseResult,
        bound_blocks,
        manifest,
    )

    scanner = scanner or scanner_for(settings)
    processor = processor or (
        NativeProcessor(settings) if settings.processor_mode == "native" else UnavailableProcessor()
    )
    identity = claim(factory, settings)
    if identity is None:
        return False
    if after_claim:
        after_claim(identity)
    prepared = prepare(factory, settings, identity, scanner, processor)
    if prepared is None:
        return True
    data, reference, policy_revision = prepared
    if isinstance(processor, NativeProcessor) and settings.ocr_mode == "spark":
        guard_fields = (
            "environment",
            "database_name",
            "instance_id",
            "data_root",
            "control_root",
            "scan_policy_revision",
            "scanner_restricted_service",
        )
        values = settings.model_dump(mode="json", include=set(guard_fields))
        values.update(
            database_url=settings.database_url.get_secret_value(),
            command_hmac_secret=settings.command_hmac_secret.get_secret_value(),
        )
        processor.ocr_authority = {
            "identity": identity,
            "policy_revision": policy_revision,
            "settings": values,
        }
    with factory() as db:
        pending_job = db.get(FileTask, identity[0])
        phase = pending_job.phase
        pending_version = (
            db.get(DocumentVersion, pending_job.version_id) if pending_job.version_id else None
        )
        filename = pending_version.original_filename if pending_version else None
        work_root = (
            FileStore(settings).path(f"processing/{pending_version.id}")
            if pending_version
            else None
        )
    try:
        outcome = (
            processor.process_version(data, filename=filename, work_root=work_root)
            if phase == "processing" and getattr(processor, "version_aware", False)
            else processor.process(data)
            if phase == "processing"
            else scanner.scan(data, checksum(data))
        )
        failure = None
    except ParseLimited as exc:
        outcome, failure = ("limited", exc.code), None
    except Exception:
        outcome, failure = (
            None,
            "PROCESSING_FAILED" if phase == "processing" else "SCAN_UNAVAILABLE",
        )
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        job = current_job(db, identity)
        if job is None:
            return True
        c = db.get(VersionCandidate, job.candidate_id) if job.candidate_id else None
        version = (
            db.get(DocumentVersion, c.version_id if c else job.version_id)
            if (not c or c.version_id)
            else None
        )
        doc = db.get(Document, c.document_id if c else version.document_id)
        try:
            if c:
                active_candidate(db, c, doc)
            if doc.lifecycle in {"private_isolated", "purging", "purged"}:
                raise ApiError(409, "DOCUMENT_UNAVAILABLE", "The document is blocked.")
            if (
                policy(db, doc, processor if phase == "processing" else scanner, filename)
                != policy_revision
            ):
                raise ApiError(
                    409, "PROCESSING_POLICY_CHANGED", "The policy changed during processing."
                )
            if FileStore(settings).read(reference) != data:
                raise ApiError(409, "OBJECT_CONTENT_MISMATCH", "The scanned bytes changed.")
            if failure:
                raise ApiError(503, failure, "File processing did not complete.")
            if (
                version
                and phase == "scan"
                and job.safety_revision
                != db.get(VersionSafetyState, version.id, populate_existing=True).revision
                and getattr(outcome, "result", None) != "infected"
            ):
                raise ApiError(
                    409, "SCAN_BASIS_CHANGED", "A newer safety action superseded this scan."
                )
            if phase == "processing":
                if not documents.safe_version(db, settings, version):
                    raise ApiError(409, "SCAN_REQUIRED", "Safety changed during processing.")
                run = db.scalar(
                    select(ProcessingRun).where(
                        ProcessingRun.task_id == job.id, ProcessingRun.attempt == job.attempt
                    )
                )
                rows = None
                if isinstance(outcome, ParseResult) and (
                    processor.evidence_kind == "real"
                    or settings.environment == "test"
                    and processor.evidence_kind == "test"
                ):
                    rows = bound_blocks(outcome, doc.id, version.id)
                    if not rows:
                        raise ApiError(409, "PROCESSING_RESULT_INVALID", "No located content.")
                    state, error = "ready", None
                else:
                    state, error = outcome
                if state not in {"ready", "limited", "failed"}:
                    state, error = "failed", "PROCESSING_RESULT_INVALID"
                if (
                    state == "ready"
                    and rows is None
                    and not (settings.environment == "test" and processor.evidence_kind == "test")
                ):
                    state, error = "failed", "PROCESSING_EVIDENCE_REQUIRED"
                run.state, run.error_code = state, error
                c.state = "ready" if state == "ready" else "blocked"
                if state == "ready":
                    generation = IndexGeneration(
                        version_id=version.id,
                        profile_ref=processor.profile,
                        state="ready",
                        manifest_ref=manifest(rows) if rows is not None else None,
                    )
                    db.add(generation)
                    db.flush()
                    if rows is not None:
                        for ordinal, values in enumerate(rows):
                            db.add(
                                ParsedChunk(generation_id=generation.id, ordinal=ordinal, **values)
                            )
                        db.flush()
                    c.generation_id = generation.id
                if state == "ready" and doc.first_shared_at is None and doc.personal_owner_id:
                    doc.current_version_id, doc.current_generation_id = version.id, generation.id
                    doc.title, doc.revision = version.display_title, doc.revision + 1
                    c.state = "activated"
                    from app.restart.version_reviews import event

                    event(
                        db,
                        c,
                        doc,
                        db.get(Operation, job.operation_id),
                        "document.version_activated",
                    )
                finish(db, job, c, error=error, phase=state)
                if state == "ready":
                    from app.restart.approvals import refresh_waiting

                    refresh_waiting(db, settings, doc.id, db.get(Operation, job.operation_id))
            else:
                if (
                    not isinstance(outcome, ScanOutcome)
                    or (outcome.result == "passed" and outcome.evidence_kind == "unavailable")
                    or outcome.result not in {"passed", "infected", "unknown", "failed"}
                    or outcome.sha256 != checksum(data)
                    or outcome.size != len(data)
                    or outcome.evidence_kind
                    not in (
                        {"real", "test", "unavailable"}
                        if settings.environment == "test"
                        else {"real", "unavailable"}
                    )
                ):
                    raise ApiError(
                        409, "SCAN_RECEIPT_INVALID", "The scanner did not attest these bytes."
                    )
                obj_id = version.object_id if version else intake.attempt(db, c.id).object_id
                receipt = ScanReceipt(
                    object_id=obj_id,
                    sha256=checksum(data),
                    size=len(data),
                    engine_ref=outcome.engine_ref,
                    evidence_kind=outcome.evidence_kind,
                    policy_revision=settings.scan_policy_revision,
                    result=outcome.result,
                )
                db.add(receipt)
                db.flush()
                if version:
                    safety = db.get(VersionSafetyState, version.id)
                    safety.latest_receipt_id = receipt.id
                    if outcome.result == "infected":
                        safety.state = "isolated"
                        event_id = str(uuid4())
                        safety.isolation_event_ref = event_id
                        db.add(
                            AuditEvent(
                                id=event_id,
                                actor_kind="system",
                                action="file.version_isolated",
                                resource_ref="file-worker",
                                target_id=version.id,
                                operation_id=job.operation_id,
                                request_id=db.get(Operation, job.operation_id).request_id,
                                result="isolated",
                                safe_error="VERSION_INFECTED",
                            )
                        )
                    elif safety.state != "isolated":
                        safety.state = "passed" if outcome.result == "passed" else "unknown"
                    if safety.state != "isolated" or outcome.result == "infected":
                        safety.effective_receipt_id = receipt.id
                    safety.revision += 1
                if outcome.result == "passed":
                    if c:
                        row = intake.attempt(db, c.id)
                        if version is None:
                            validate_format(data, row.media_type)
                            version = intake.accept_version(db, row, c, receipt)
                        if documents.safe_version(db, settings, version):
                            c.state = "processing"
                            db.add(
                                FileTask(
                                    candidate_id=c.id,
                                    version_id=version.id,
                                    operation_id=job.operation_id,
                                    phase="processing",
                                )
                            )
                            job.state, job.token = "complete", None
                            c.revision += 1
                            db.get(Installation, 1).revision += 1
                            op = db.get(Operation, job.operation_id)
                            op.phase = "processing"
                            record_result(
                                db,
                                op,
                                aggregate_kind="candidate",
                                revision=c.revision,
                                result="accepted",
                            )
                        else:
                            finish(db, job, c, error="SAFETY_RESTORATION_REQUIRED")
                        # Part cleanup failure never removes an accepted original.
                        try:
                            intake.temporary_cleanup(db, settings, row)
                        except ApiError:
                            row.cleanup_state = "retry_wait"
                    else:
                        finish(db, job, None, phase="scan_passed")
                elif outcome.result == "infected" and version is None:
                    row = intake.attempt(db, c.id)
                    row.state, row.cleanup_state, c.state = "rejected", "pending", "blocked"
                    # Commit rejection and its receipt before irreversible temporary-file cleanup.
                    job.phase, job.state, job.token = "cleanup", "queued", None
                    c.revision += 1
                    op = db.get(Operation, job.operation_id)
                    op.phase, op.safe_error = "cleanup", "REJECTED_INFECTED"
                    db.get(Installation, 1).revision += 1
                    record_result(
                        db, op, aggregate_kind="candidate", revision=c.revision, result="accepted"
                    )
                else:
                    finish(
                        db,
                        job,
                        c,
                        error="VERSION_INFECTED"
                        if outcome.result == "infected"
                        else "SCAN_UNAVAILABLE",
                    )
        except ApiError as exc:
            if phase == "processing":
                run = db.scalar(
                    select(ProcessingRun).where(
                        ProcessingRun.task_id == job.id, ProcessingRun.attempt == job.attempt
                    )
                )
                if run:
                    run.state, run.error_code = "failed", exc.code
            finish(db, job, c, error=exc.code)
    return True


def validate_format(data, media_type):
    prefixes = {
        "application/pdf": (b"%PDF-",),
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/tiff": (b"II*\0", b"MM\0*"),
        "application/msword": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
        "application/vnd.ms-excel": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
        "application/vnd.ms-powerpoint": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    }
    valid = True
    if media_type.startswith("text/"):
        # Encoding support belongs to C; admission retains the scanned original bytes.
        valid = True
    elif "openxmlformats" in media_type:
        valid = data.startswith(b"PK\x03\x04")
    else:
        valid = data.startswith(prefixes.get(media_type, (b"\0unsupported",)))
    if not valid:
        raise ApiError(409, "FILE_FORMAT_MISMATCH", "The declared file signature does not match.")


def enqueue_rescan(db, settings, version_id):
    marker = lock_installation(db)
    verify_current(db, settings)
    version = db.get(DocumentVersion, version_id)
    if version is None:
        documents.unavailable()
    doc = db.get(Document, version.document_id)
    if doc.lifecycle in {"purging", "purged", "private_isolated"}:
        documents.unavailable()
    op = Operation(
        actor_key="system:file-safety",
        method="CLI",
        resource_ref="rescan",
        key=str(uuid4()),
        command_hash="0" * 64,
        action="file.rescan",
        request_id=str(uuid4()),
        target_id=version.id,
        state="pending",
        phase="scan",
    )
    db.add(op)
    db.flush()
    safety = db.get(VersionSafetyState, version.id)
    if safety.state != "isolated":
        safety.state = "unknown"
    safety.latest_receipt_id = None
    safety.revision += 1
    db.add(
        FileTask(
            version_id=version.id, operation_id=op.id, phase="scan", safety_revision=safety.revision
        )
    )
    marker.revision += 1
    record_result(
        db, op, aggregate_kind="version_safety", revision=safety.revision, result="accepted"
    )
    db.commit()
    return op.id


def main():
    parser = argparse.ArgumentParser(
        description="Restart-only durable file worker; no legacy tasks."
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--rescan")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    factory = sessions(engine)
    if args.rescan:
        with factory() as db:
            print(json.dumps({"operation_id": enqueue_rescan(db, settings, args.rescan)}))
        return
    while True:
        worked = guarded_poll(run_one, factory, settings, once=args.once)
        if args.once:
            print(json.dumps({"worked": worked}))
            break
        if not worked:
            sleep(1)


if __name__ == "__main__":
    main()
