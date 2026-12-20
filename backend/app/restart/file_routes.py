from contextlib import nullcontext
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import content, intake
from app.restart.commands import decode_cursor, encode_cursor, etag, operation_view
from app.restart.context import assert_context, current_context, visitor_context
from app.restart.customer_schemas import EmptyCommand
from app.restart.file_schemas import (
    CandidateRetry,
    CandidateView,
    ContentGrantView,
    ContentRequest,
    DigestBody,
    FileCommandResult,
    PartFingerprint,
    UploadCreate,
    UploadView,
)
from app.restart.models import AuditEvent, ContentGrant, Document, IntakeAttempt, VersionCandidate
from app.restart.schemas import Page
from app.restart.service import resource
from app.restart.visitors import COOKIE, find_session, public_slot


def install_file_routes(app, router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]
    bearer = HTTPBearer(auto_error=False)

    def context(db, actor_id, request):
        return current_context(db, actor_id, str(request.state.request_id))

    def mixed_context(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if "Authorization" in request.headers or "X-Dev-Subject" in request.headers:
            return context(db, get_actor(request, db, credentials), request)
        row = find_session(db, settings, request.cookies.get(COOKIE))
        request.state.actor_kind, request.state.visitor_session_id = "visitor", row.id
        return visitor_context(db, row.id, str(request.state.request_id))

    Context = Annotated[object, Depends(mixed_context)]

    def public_context(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if "Authorization" in request.headers or "X-Dev-Subject" in request.headers:
            get_actor(request, db, credentials)
        session = find_session(db, settings, request.cookies.get(COOKIE))
        request.state.actor_kind, request.state.actor_id = "visitor", None
        request.state.visitor_session_id = session.id
        return visitor_context(db, session.id, str(request.state.request_id))

    PublicContext = Annotated[object, Depends(public_context)]

    def read_event(db, ctx, action, target_id):
        assert_context(db, ctx)
        db.add(
            AuditEvent(
                actor_kind=ctx.kind,
                actor_user_id=ctx.user_id,
                visitor_session_id=ctx.visitor_session_id,
                action=action,
                resource_ref=action,
                target_id=target_id,
                request_id=ctx.request_id,
                result="read",
            )
        )
        db.commit()
        assert_context(db, ctx)

    def result(db, actor_id, request, op, *, created=False):
        c, _, ctx = intake.candidate(db, actor_id, op.target_id, str(request.state.request_id))
        row = intake.attempt(db, c.id)
        view = FileCommandResult(
            **operation_view(op).model_dump(),
            candidate=intake.candidate_view(db, c),
            upload=intake.upload_view(db, row) if row else None,
        )
        assert_context(db, ctx)
        return JSONResponse(
            status_code=202 if op.state == "pending" else 201 if created else 200,
            content=view.model_dump(mode="json"),
            headers={"ETag": etag(c.revision)},
        )

    @router.post(
        "/uploads",
        response_model=FileCommandResult,
        status_code=201,
        responses={202: {"model": FileCommandResult}},
    )
    def create(
        payload: UploadCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        op = intake.start(
            db, settings, actor_id, str(request.state.request_id), payload, key, match
        )
        return result(db, actor_id, request, op, created=True)

    @router.get("/uploads/{upload_id}", response_model=UploadView)
    def upload(upload_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB):
        row = resource(db, IntakeAttempt, str(upload_id))
        c, _, ctx = intake.candidate(db, actor_id, row.candidate_id, str(request.state.request_id))
        if row.uploaded_by != actor_id:
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
        view = intake.upload_view(db, row)
        read_event(db, ctx, "file.upload_read", row.id)
        response.headers["ETag"] = etag(c.revision)
        return view

    @router.put(
        "/uploads/{upload_id}/parts/{number}",
        response_model=FileCommandResult,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                },
            }
        },
    )
    async def part(
        upload_id: UUID,
        number: int,
        request: Request,
        actor_id: Actor,
        db: DB,
        sha256: Annotated[str, Header(alias="X-Content-SHA256")],
        key: Key = None,
    ):
        intake.require_employee(db, actor_id, str(request.state.request_id))
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > settings.upload_part_bytes:
                raise ApiError(413, "UPLOAD_PART_LIMIT", "The upload part exceeds its limit.")
            data.extend(chunk)
        try:
            payload = PartFingerprint(sha256=sha256, size=len(data))
        except ValidationError as exc:
            raise ApiError(
                400, "VALIDATION_ERROR", "A part checksum and bytes are required."
            ) from exc
        op = intake.put_part(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(upload_id),
            number,
            payload,
            bytes(data),
            key,
        )
        return result(db, actor_id, request, op)

    @router.post(
        "/uploads/{upload_id}/complete",
        response_model=FileCommandResult,
        status_code=202,
        responses={200: {"model": FileCommandResult}},
    )
    def complete(
        upload_id: UUID,
        payload: DigestBody,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        op = intake.change(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(upload_id),
            payload,
            key,
            match,
            "complete",
        )
        return result(db, actor_id, request, op)

    @router.get("/candidates/{candidate_id}", response_model=CandidateView)
    def candidate(
        candidate_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB
    ):
        c, _, ctx = intake.candidate(db, actor_id, str(candidate_id), str(request.state.request_id))
        view = intake.candidate_view(db, c)
        read_event(db, ctx, "file.candidate_read", c.id)
        response.headers["ETag"] = etag(c.revision)
        return view

    @router.get("/documents/{document_id}/candidates", response_model=Page[CandidateView])
    def candidates(
        document_id: UUID,
        request: Request,
        actor_id: Actor,
        db: DB,
        limit: int = Query(50, ge=1, le=100),
        cursor: str | None = Query(None, max_length=4096),
    ):
        ctx = intake.require_employee(db, actor_id, str(request.state.request_id))
        doc = resource(db, Document, str(document_id))
        from app.restart import documents

        rows = [
            c
            for c in db.scalars(
                select(VersionCandidate).where(VersionCandidate.document_id == doc.id)
            )
            if documents.candidate_allowed(db, ctx, doc, c)
        ]
        if not documents.worklist_allowed(db, ctx, doc) and not rows:
            documents.unavailable()
        stamp = {
            "actor": actor_id,
            "revision": ctx.revision,
            "collection": f"candidates:{doc.id}",
            "limit": limit,
        }
        after = decode_cursor(settings, cursor, stamp) if cursor else None
        rows = sorted((r for r in rows if not after or r.id > after), key=lambda r: r.id)
        more, rows = len(rows) > limit, rows[:limit]
        result = {
            "items": [intake.candidate_view(db, c) for c in rows],
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**stamp, "last_id": rows[-1].id})
            if more
            else None,
        }
        read_event(db, ctx, "file.candidates_read", doc.id)
        return result

    @router.post(
        "/candidates/{candidate_id}/retry",
        response_model=FileCommandResult,
        status_code=202,
        responses={200: {"model": FileCommandResult}},
    )
    def retry(
        candidate_id: UUID,
        payload: CandidateRetry,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        op = intake.change(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(candidate_id),
            payload,
            key,
            match,
            "retry",
        )
        return result(db, actor_id, request, op)

    @router.post(
        "/candidates/{candidate_id}/withdraw",
        response_model=FileCommandResult,
        responses={202: {"model": FileCommandResult}},
    )
    def withdraw(
        candidate_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        op = intake.change(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(candidate_id),
            payload,
            key,
            match,
            "withdraw",
        )
        return result(db, actor_id, request, op)

    def grant_result(db, ctx, payload, key, route):
        row = content.issue(db, settings, ctx, payload, key, route)
        content.resolve(db, settings, ctx, row.id)
        return ContentGrantView(
            grant_id=row.id, content_url=f"/api/v1/content/{row.id}", expires_at=row.expires_at
        )

    @router.post("/document-content-grants", response_model=ContentGrantView, status_code=201)
    def grant(payload: ContentRequest, request: Request, actor_id: Actor, db: DB, key: Key = None):
        return grant_result(
            db, context(db, actor_id, request), payload, key, "/api/v1/document-content-grants"
        )

    @router.post(
        "/public/document-content-grants", response_model=ContentGrantView, status_code=201
    )
    def public_grant(payload: ContentRequest, ctx: PublicContext, db: DB, key: Key = None):
        with (
            public_slot(factory, settings, ctx.visitor_session_id)
            if ctx.kind == "visitor"
            else nullcontext()
        ):
            return grant_result(db, ctx, payload, key, "/api/v1/public/document-content-grants")

    @router.get(
        "/content/{grant_id}",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            206: {
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                }
            },
        },
    )
    def original(
        grant_id: UUID,
        request: Request,
        ctx: Context,
        db: DB,
        range_value: Annotated[str | None, Header(alias="Range")] = None,
    ):
        grant = resource(db, ContentGrant, str(grant_id))
        if grant.visitor_session_id and ctx.kind != "visitor":
            session = find_session(db, settings, request.cookies.get(COOKIE))
            ctx = visitor_context(db, session.id, ctx.request_id)
            request.state.actor_kind, request.state.actor_id = "visitor", None
            request.state.visitor_session_id = session.id
        with (
            public_slot(factory, settings, ctx.visitor_session_id, download=True)
            if ctx.kind == "visitor"
            else nullcontext()
        ):
            row, version = content.resolve(db, settings, ctx, str(grant_id))
            data = content.read_verified(db, settings, version)
            body, status, headers = content.response_parts(data, version, range_value)
            read_event(db, ctx, "file.content_read", row.version_id)
            content.resolve(db, settings, ctx, str(grant_id))
            return Response(
                content=body,
                status_code=status,
                media_type="application/octet-stream",
                headers=headers,
            )
