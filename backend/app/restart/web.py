"""Explicit web requests and full-page intake under the actual employee identity."""

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents, intake
from app.restart.commands import begin_command, etag, record_result
from app.restart.context import assert_context, current_context
from app.restart.file_schemas import DigestBody, PartFingerprint, UploadCreate
from app.restart.file_store import checksum
from app.restart.models import VersionCandidate
from app.restart.web_models import WebCapture, WebResult, WebSearch
from app.restart.web_provider import WebProvider
from app.restart.web_schemas import WebCaptureView, WebResultView, WebSearchView


def employee(db, actor_id, request_id):
    ctx = current_context(db, actor_id, request_id)
    if ctx.kind != "employee":
        raise ApiError(403, "WEB_SEARCH_FORBIDDEN", "Only employees may use web sources.")
    return ctx


def owned_search(db, actor_id, identity):
    row = db.get(WebSearch, identity, populate_existing=True)
    if row is None or row.owner_id != actor_id:
        documents.unavailable()
    return row


def owned_result(db, actor_id, identity):
    row = db.get(WebResult, identity)
    if row is None:
        documents.unavailable()
    parent = owned_search(db, actor_id, row.search_id)
    if parent.state != "completed":
        documents.unavailable()
    return row


def search_view(db, actor_id, row):
    owned_search(db, actor_id, row.id)
    return WebSearchView(
        id=row.id,
        operation_id=row.operation_id,
        status=row.state,
        safe_error=row.safe_error,
        query=row.query,
        results=[
            WebResultView.model_validate(r, from_attributes=True)
            for r in db.scalars(
                select(WebResult).where(WebResult.search_id == row.id).order_by(WebResult.id)
            )
        ]
        if row.state == "completed"
        else [],
    )


def search(db, settings, actor_id, request_id, payload, key, *, run_id=None, provider=None):
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource="/api/v1/knowledge/web-searches",
        key=key,
        payload=payload,
        action="web.search",
        request_id=request_id,
        authorize=lambda: employee(db, actor_id, request_id),
    )
    if replay:
        return owned_search(db, actor_id, op.target_id)
    row = WebSearch(
        owner_id=actor_id,
        operation_id=op.id,
        run_id=run_id,
        query=payload.outbound_query,
        provider_ref=settings.web_provider_ref,
    )
    db.add(row)
    db.flush()
    op.target_id, op.phase = row.id, "running"
    record_result(db, op, aggregate_kind="web_search", revision=1, result="accepted")
    # Admission is durable before the billable request. Replay never sends again.
    db.commit()
    from app.restart.control import verify_current
    from app.restart.database import lock_installation

    lock_installation(db)
    verify_current(db, settings)
    employee(db, actor_id, request_id)
    try:
        rows = (provider or WebProvider(settings)).search(row.query)
        for value in rows:
            db.add(WebResult(search_id=row.id, **value))
        row.state, op.state, op.phase = "completed", "applied", "completed"
    except ApiError as exc:
        row.state, row.safe_error = "failed", exc.code
        op.state, op.phase, op.safe_error = "failed", "failed", exc.code
    record_result(db, op, aggregate_kind="web_search", revision=2, result=op.state)
    db.commit()
    assert_context(db, employee(db, actor_id, request_id))
    return row


def capture_view(db, actor_id, row):
    if row is None or row.owner_id != actor_id:
        documents.unavailable()
    # A purge leaves only an opaque receipt; no path back through the old result.
    return WebCaptureView(
        id=row.id,
        operation_id=row.operation_id,
        status=row.state,
        safe_error=row.safe_error,
        document_id=row.document_id,
        candidate_id=row.candidate_id,
        source_url=row.source_url,
        saved_at=row.saved_at,
    )


def save(db, settings, actor_id, request_id, identity, payload, key, *, provider=None):
    def allowed():
        employee(db, actor_id, request_id)
        owned_result(db, actor_id, identity)

    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource=f"/api/v1/knowledge/web-results/{identity}/captures",
        key=key,
        payload=payload,
        action="web.save",
        request_id=request_id,
        authorize=allowed,
    )
    if replay:
        return db.get(WebCapture, op.target_id)
    result = owned_result(db, actor_id, identity)
    capture = WebCapture(
        owner_id=actor_id,
        operation_id=op.id,
        result_id=result.id,
        source_url=result.url,
    )
    db.add(capture)
    db.flush()
    op.target_id, op.phase = capture.id, "fetching"
    record_result(db, op, aggregate_kind="web_capture", revision=1, result="accepted")
    db.commit()
    from app.restart.control import verify_current
    from app.restart.database import lock_installation

    lock_installation(db)
    verify_current(db, settings)
    allowed()
    try:
        body, proof = (provider or WebProvider(settings)).fetch(result.url)
        data = body.encode("utf-8")
        child = intake.start(
            db,
            settings,
            actor_id,
            request_id,
            UploadCreate(
                title=result.title,
                filename="saved-page.md",
                size=len(data),
                declared_format="md",
                initial_processing_policy=payload.initial_processing_policy,
            ),
            f"web-{op.id}-upload",
            None,
            origin_kind="web_saved",
        )
        candidate = db.get(VersionCandidate, child.target_id)
        upload = intake.attempt(db, candidate.id)
        capture.document_id, capture.candidate_id = candidate.document_id, candidate.id
        capture.evidence = {
            "reference": proof,
            "sha256": checksum(data),
            "complete": True,
            "retention_allowed": True,
            "user_confirmed": True,
        }
        db.commit()
        for start in range(0, len(data), upload.part_bytes):
            part = data[start : start + upload.part_bytes]
            number = start // upload.part_bytes + 1
            intake.put_part(
                db,
                settings,
                actor_id,
                request_id,
                upload.id,
                number,
                PartFingerprint(sha256=checksum(part), size=len(part)),
                part,
                f"web-{op.id}-part-{number}",
            )
        intake.change(
            db,
            settings,
            actor_id,
            request_id,
            upload.id,
            DigestBody(sha256=checksum(data)),
            f"web-{op.id}-complete",
            etag(candidate.revision),
            "complete",
        )
        capture.state, op.state, op.phase = "intake_pending", "applied", "intake_pending"
    except ApiError as exc:
        capture.state, capture.safe_error = "failed", exc.code
        op.state, op.phase, op.safe_error = "failed", "failed", exc.code
    record_result(db, op, aggregate_kind="web_capture", revision=2, result=op.state)
    db.commit()
    employee(db, actor_id, request_id)
    return capture


def evidence(db, ctx, run_id):
    row = db.scalar(select(WebSearch).where(WebSearch.run_id == run_id))
    if row is None or row.owner_id != ctx.user_id or ctx.kind != "employee":
        raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Web source authority changed.")
    if row.state != "completed":
        raise ApiError(503, row.safe_error or "WEB_RESULT_UNCONFIRMED", "Web search incomplete.")
    return [
        {
            "ref": r.id,
            "web_result_id": r.id,
            "source_kind": "web",
            "url": r.url,
            "title": r.title,
            "text": r.snippet,
            "retrieved_at": r.retrieved_at.isoformat(),
        }
        for r in db.scalars(
            select(WebResult).where(WebResult.search_id == row.id).order_by(WebResult.id)
        )
    ]


def provenance(db, document_id, version_id=None):
    row = db.scalar(select(WebCapture).where(WebCapture.document_id == document_id))
    if row and version_id:
        candidate = db.get(VersionCandidate, row.candidate_id)
        if not candidate or candidate.version_id != version_id:
            return None
    return (
        {"source_kind": "web_saved", "url": row.source_url, "saved_at": row.saved_at.isoformat()}
        if row and row.source_url
        else None
    )


def clear_document(db, document_id):
    for row in db.scalars(select(WebCapture).where(WebCapture.document_id == document_id)):
        row.result_id, row.source_url, row.evidence = None, None, {}
        row.state, row.safe_error = "cleared", None


def clear_run_context(db, run_ids):
    from app.restart.models import AnswerSegment, Citation

    results = set()
    for row in db.scalars(select(WebSearch).where(WebSearch.run_id.in_(run_ids))):
        row.query, row.state, row.safe_error = "", "cleared", "PERSONAL_CONTENT_CLEARED"
        db.flush()
        for result in db.scalars(select(WebResult).where(WebResult.search_id == row.id)):
            result.title, result.url, result.snippet = "", "", ""
            results.add(result.id)
    citations = list(db.scalars(select(Citation).where(Citation.web_result_id.in_(results))))
    identities = {c.id for c in citations}
    for citation in citations:
        citation.cleared = True
    for segment in db.scalars(select(AnswerSegment)):
        if identities.intersection(segment.source_ids):
            segment.body, segment.cleared = None, True


def verify_cleared_context(db, run_ids):
    for row in db.scalars(select(WebSearch).where(WebSearch.run_id.in_(run_ids))):
        if row.query or any(
            r.title or r.url or r.snippet
            for r in db.scalars(select(WebResult).where(WebResult.search_id == row.id))
        ):
            raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Associated web context remains.")
