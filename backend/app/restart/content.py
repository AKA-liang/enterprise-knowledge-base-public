"""Purpose-bound, current-actor original access. No object-store URLs are exposed."""

import re
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.audit import aware
from app.restart.commands import begin_command, record_result
from app.restart.context import refresh_context
from app.restart.file_store import FileStore, checksum
from app.restart.models import (
    ContentGrant,
    Document,
    DocumentVersion,
    FileObject,
    VersionCandidate,
    now,
)
from app.restart.service import resource


def require_version(db, settings, context, document_id, version_id, purpose):
    from app.restart.approvals import review_content_allowed

    context = refresh_context(db, context)
    doc = resource(db, Document, document_id)
    version = resource(db, DocumentVersion, version_id)
    if version.document_id != doc.id or doc.lifecycle in {"private_isolated", "purging", "purged"}:
        documents.unavailable()
    permitted = False
    if doc.lifecycle == "available":
        permitted = version.id == doc.current_version_id and documents.can_current(
            db, settings, context, doc
        )
        c = db.scalar(
            select(VersionCandidate).where(VersionCandidate.version_id == version.id).limit(1)
        )
        permitted |= bool(c and documents.candidate_allowed(db, context, doc, c))
    if purpose == "trace":
        permitted |= documents.history_allowed(db, context, doc)
    if purpose in {"preview", "download"}:
        permitted |= review_content_allowed(db, settings, context, doc.id, version.id)
    if not permitted:
        documents.unavailable()
    if not documents.safe_version(db, settings, version):
        raise ApiError(409, "SCAN_REQUIRED", "The original requires a current valid scan.")
    return version


def read_verified(db, settings, version):
    obj = db.get(FileObject, version.object_id, populate_existing=True)
    data = FileStore(settings).read(obj.storage_ref)
    if len(data) != obj.size or checksum(data) != obj.sha256:
        raise ApiError(
            409, "OBJECT_CONTENT_MISMATCH", "The original differs from its scan receipt."
        )
    return data


def issue(db, settings, context, payload, key, route):
    op, replay = begin_command(
        db,
        settings,
        actor_id=context.user_id,
        actor_key=context.user_id or f"visitor:{context.visitor_session_id}",
        method="POST",
        resource=route,
        key=key,
        payload=payload,
        action="file.content_grant",
        request_id=context.request_id,
        authorize=lambda: require_version(
            db,
            settings,
            context,
            str(payload.document_id),
            str(payload.version_id),
            payload.purpose,
        ),
    )
    if replay:
        return resource(db, ContentGrant, op.target_id)
    version = require_version(
        db, settings, context, str(payload.document_id), str(payload.version_id), payload.purpose
    )
    read_verified(db, settings, version)
    row = ContentGrant(
        document_id=str(payload.document_id),
        version_id=version.id,
        actor_user_id=context.user_id,
        visitor_session_id=context.visitor_session_id,
        purpose=payload.purpose,
        expires_at=now() + timedelta(seconds=settings.content_grant_seconds),
    )
    db.add(row)
    db.flush()
    op.target_id, op.state, op.phase = row.id, "applied", "issued"
    record_result(db, op, aggregate_kind="content_grant", revision=1, result="applied")
    db.commit()
    return row


def resolve(db, settings, context, grant_id):
    row = resource(db, ContentGrant, grant_id)
    if (
        row.actor_user_id != context.user_id
        or row.visitor_session_id != context.visitor_session_id
        or aware(row.expires_at) <= now()
    ):
        documents.unavailable()
    version = require_version(db, settings, context, row.document_id, row.version_id, row.purpose)
    return row, version


def response_parts(data, version, range_value):
    size = len(data)
    headers = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Content-Disposition": "attachment; filename*=UTF-8''"
        + quote(version.original_filename or "original", safe=""),
    }
    if range_value is None:
        return data, 200, headers
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_value)
    if match is None or not any(match.groups()):
        raise ApiError(416, "INVALID_RANGE", "Use a single valid byte range.")
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last) if last else size - 1, size - 1)
    else:
        start, end = max(0, size - int(last)), size - 1
    if start > end or start >= size:
        raise ApiError(416, "INVALID_RANGE", "This range is outside the original.")
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return data[start : end + 1], 206, headers
