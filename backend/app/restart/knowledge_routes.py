"""Search, grounded chat and original positions under the current actor's authority."""

from contextlib import contextmanager, nullcontext
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, select

from app.core.errors import ApiError
from app.restart import content, documents, knowledge
from app.restart.chat_model import ChatModel
from app.restart.commands import begin_command, decode_cursor, encode_cursor, record_result
from app.restart.context import assert_context, current_context, refresh_context, visitor_context
from app.restart.knowledge_schemas import (
    ChatCreate,
    ChatRunView,
    CitationView,
    ConversationRef,
    ConversationView,
    SearchPage,
    SearchRequest,
    SourcePreview,
)
from app.restart.models import AuditEvent, ChatRun, Citation, Conversation, DocumentVersion
from app.restart.schemas import Page
from app.restart.visitors import COOKIE, find_session, public_slot


def install_knowledge_routes(router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    bearer = HTTPBearer(auto_error=False)

    def actor(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if "Authorization" in request.headers or "X-Dev-Subject" in request.headers:
            identity = get_actor(request, db, credentials)
            if not request.url.path.startswith("/api/v1/public/knowledge/"):
                return current_context(db, identity, str(request.state.request_id))
        row = find_session(db, settings, request.cookies.get(COOKIE))
        request.state.actor_kind, request.state.visitor_session_id = "visitor", row.id
        request.state.actor_id = None
        return visitor_context(db, row.id, str(request.state.request_id))

    Context = Annotated[object, Depends(actor)]

    @contextmanager
    def slot(ctx, db, *, download=False):
        with (
            public_slot(factory, settings, ctx.visitor_session_id, download=download)
            if ctx.kind == "visitor"
            else nullcontext()
        ):
            try:
                yield
            except Exception:
                # Release a rejected command's transaction before the public
                # lease is retired through its independent database session.
                db.rollback()
                raise

    def read(db, ctx, action, target=None):
        assert_context(db, ctx)
        db.add(
            AuditEvent(
                actor_kind=ctx.kind,
                actor_user_id=ctx.user_id,
                visitor_session_id=ctx.visitor_session_id,
                action=action,
                resource_ref=action,
                target_id=target,
                request_id=ctx.request_id,
                result="read",
            )
        )
        db.commit()
        assert_context(db, ctx)

    @router.post("/knowledge/search", response_model=SearchPage)
    def search(payload: SearchRequest, ctx: Context, db: DB):
        with slot(ctx, db):
            result = knowledge.search(db, settings, ctx, payload)
            read(db, ctx, "knowledge.search")
            return result

    @router.post("/knowledge/chat-runs", response_model=ChatRunView, status_code=202)
    def create(payload: ChatCreate, ctx: Context, db: DB, key: Key = None):
        with slot(ctx, db):
            if payload.selection.mode == "documents" and (
                payload.scope == "business" or payload.web.enabled
            ):
                raise ApiError(
                    400, "INVALID_QUERY_SCOPE", "Selected documents cannot expand sources."
                )
            if payload.web.enabled and ctx.kind != "employee":
                raise ApiError(
                    403,
                    "WEB_SEARCH_FORBIDDEN",
                    "Only employees may request web sources.",
                )
            if payload.web.enabled:
                from pydantic import ValidationError

                from app.restart.web_schemas import WebSearchCreate

                try:
                    WebSearchCreate(question=payload.question, keywords=payload.web.keywords)
                except ValidationError as exc:
                    raise ApiError(
                        400, "WEB_QUERY_LIMIT", "Use explicit keywords within 128 characters."
                    ) from exc
            if payload.scope == "business" and ctx.kind == "visitor":
                raise ApiError(
                    403, "BUSINESS_QUERY_FORBIDDEN", "Visitors cannot query business records."
                )
            op, replay = begin_command(
                db,
                settings,
                actor_id=ctx.user_id,
                actor_key=knowledge.actor_key(ctx),
                method="POST",
                resource="/api/v1/knowledge/chat-runs",
                key=key,
                payload=payload,
                action="knowledge.chat",
                request_id=ctx.request_id,
                # The original command may have advanced the global revision while we
                # waited for its lock. Still require the same identity and access rights.
                authorize=lambda: assert_context(db, ctx, check_revision=False),
            )
            ctx = refresh_context(db, ctx)
            if replay:
                run = knowledge.owned_run(db, ctx, op.target_id)
            else:
                conversation = (
                    knowledge.owned_conversation(db, ctx, str(payload.conversation_id))
                    if payload.conversation_id
                    else Conversation(actor_key=knowledge.actor_key(ctx))
                )
                if not payload.conversation_id:
                    db.add(conversation)
                    db.flush()
                plan = []
                if (
                    payload.scope != "auto"
                    or payload.selection.mode == "documents"
                    or ctx.kind == "visitor"
                ):
                    plan, _ = knowledge.processing_plan(
                        db,
                        settings,
                        ctx,
                        payload.selection,
                        payload.question,
                        ChatModel(settings),
                        scope="business" if payload.scope == "business" else "documents",
                    )
                run = ChatRun(
                    conversation_id=conversation.id,
                    operation_id=op.id,
                    question=payload.question,
                    selection=payload.selection.model_dump(mode="json"),
                    query_scope=payload.scope,
                    web_choice=payload.web.model_dump(mode="json"),
                    plan=plan,
                )
                db.add(run)
                db.flush()
                op.target_id, op.phase = run.id, "queued"
                record_result(
                    db, op, aggregate_kind="chat_run", revision=op.revision, result="accepted"
                )
                db.commit()
            result = knowledge.run_view(db, settings, ctx, run)
            assert_context(db, ctx)
            return result

    @router.get("/knowledge/chat-runs/{run_id}", response_model=ChatRunView)
    def run(run_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            result = knowledge.run_view(
                db, settings, ctx, knowledge.owned_run(db, ctx, str(run_id))
            )
            read(db, ctx, "knowledge.chat_read", str(run_id))
            return result

    @router.get("/knowledge/conversations", response_model=Page[ConversationRef])
    def conversations(
        ctx: Context,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        with slot(ctx, db):
            basis = {
                "actor": knowledge.actor_key(ctx),
                "revision": ctx.revision,
                "collection": "knowledge.conversations",
                "limit": limit,
            }
            after = decode_cursor(settings, cursor, basis) if cursor else None
            query = select(Conversation).where(Conversation.actor_key == knowledge.actor_key(ctx))
            if after:
                previous = knowledge.owned_conversation(db, ctx, after)
                query = query.where(
                    or_(
                        Conversation.created_at < previous.created_at,
                        (Conversation.created_at == previous.created_at)
                        & (Conversation.id < previous.id),
                    )
                )
            rows = list(
                db.scalars(
                    query.order_by(Conversation.created_at.desc(), Conversation.id.desc()).limit(
                        limit + 1
                    )
                )
            )
            more, rows = len(rows) > limit, rows[:limit]
            read(db, ctx, "knowledge.conversations_read")
            return {
                "items": [ConversationRef(id=r.id) for r in rows],
                "has_more": more,
                "next_cursor": encode_cursor(settings, {**basis, "last_id": rows[-1].id})
                if more
                else None,
            }

    @router.get("/knowledge/conversations/{conversation_id}", response_model=ConversationView)
    def conversation(conversation_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            row = knowledge.owned_conversation(db, ctx, str(conversation_id))
            result = ConversationView(
                id=row.id,
                messages=[
                    knowledge.run_view(db, settings, ctx, r)
                    for r in db.scalars(
                        select(ChatRun)
                        .where(ChatRun.conversation_id == row.id)
                        .order_by(ChatRun.created_at, ChatRun.id)
                    )
                ],
            )
            read(db, ctx, "knowledge.conversation_read", row.id)
            return result

    @router.get("/knowledge/citations/{citation_id}", response_model=CitationView)
    def citation(citation_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            row = db.get(Citation, str(citation_id))
            if row is None:
                documents.unavailable()
            result = knowledge.citation_view(db, settings, ctx, row)
            read(db, ctx, "knowledge.citation_read", row.id)
            return result

    def preview(db, ctx, identity, historical):
        row = knowledge.source_chunk(db, settings, ctx, identity, historical=historical)
        prefix = "/api/v1/public/knowledge" if ctx.kind == "visitor" else "/api/v1/knowledge"
        base = f"{prefix}/{'citations' if historical else 'chunks'}/{identity}"
        result = SourcePreview(
            source=row,
            original_url=base + "/original",
            image_url=(
                base + "/image" if row.anchor.kind in {"image_region", "pdf_page"} else None
            ),
        )
        read(db, ctx, "knowledge.source_read", identity)
        return result

    @router.get("/knowledge/chunks/{chunk_id}", response_model=SourcePreview)
    def chunk(chunk_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            return preview(db, ctx, str(chunk_id), False)

    @router.get("/knowledge/citations/{citation_id}/source", response_model=SourcePreview)
    def cited_source(citation_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            return preview(db, ctx, str(citation_id), True)

    binary = {200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}}

    def image(db, ctx, identity, historical):
        source = knowledge.source_chunk(db, settings, ctx, identity, historical=historical)
        data = knowledge.source_image(db, settings, source)
        read(db, ctx, "knowledge.source_image", identity)
        return Response(data, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})

    @router.get("/knowledge/chunks/{chunk_id}/image", response_class=Response, responses=binary)
    def chunk_image(chunk_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            return image(db, ctx, str(chunk_id), False)

    @router.get(
        "/knowledge/citations/{citation_id}/image", response_class=Response, responses=binary
    )
    def citation_image(citation_id: UUID, ctx: Context, db: DB):
        with slot(ctx, db):
            return image(db, ctx, str(citation_id), True)

    original_response = {
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        }
    }

    def original(db, ctx, identity, historical):
        with (
            public_slot(factory, settings, ctx.visitor_session_id, download=True)
            if ctx.kind == "visitor"
            else nullcontext()
        ):
            source = knowledge.source_chunk(db, settings, ctx, identity, historical=historical)
            version = db.get(DocumentVersion, str(source.version_id))
            data, status, headers = content.response_parts(
                content.read_verified(db, settings, version), version, None
            )
            read(db, ctx, "knowledge.original_read", identity)
            return Response(
                data, status_code=status, media_type="application/octet-stream", headers=headers
            )

    @router.get(
        "/knowledge/chunks/{chunk_id}/original",
        response_class=Response,
        responses=original_response,
    )
    def chunk_original(chunk_id: UUID, ctx: Context, db: DB):
        return original(db, ctx, str(chunk_id), False)

    @router.get(
        "/knowledge/citations/{citation_id}/original",
        response_class=Response,
        responses=original_response,
    )
    def citation_original(citation_id: UUID, ctx: Context, db: DB):
        return original(db, ctx, str(citation_id), True)

    # Public URLs reuse the same handlers, with actor() fixing the audience to
    # the visitor session even when a valid employee credential is also present.
    for route in list(router.routes):
        if not getattr(route, "path", "").startswith("/api/v1/knowledge/"):
            continue
        public_path = route.path.removeprefix(router.prefix).replace(
            "/knowledge/", "/public/knowledge/", 1
        )
        router.add_api_route(
            public_path,
            route.endpoint,
            methods=route.methods,
            response_model=route.response_model,
            status_code=route.status_code,
            response_class=route.response_class,
            responses=route.responses,
        )
