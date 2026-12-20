from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart import approvals, scope_batches, workspaces
from app.restart.approval_schemas import (
    ApprovalCommandResult,
    ApprovalCreate,
    ApprovalDecisionCreate,
    ApprovalQuery,
    ApprovalView,
    ScopeBatchCommandResult,
    ScopeBatchCreate,
    ScopeBatchDecision,
    ScopeBatchView,
)
from app.restart.commands import decode_cursor, encode_cursor, etag, operation_view
from app.restart.context import assert_context, current_context
from app.restart.customer_schemas import EmptyCommand
from app.restart.models import ApprovalRequest, AuditEvent, Document
from app.restart.schemas import Page
from app.restart.service import resource


def install_approval_routes(router, settings, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]

    def context(db, actor_id, request):
        return current_context(db, actor_id, str(request.state.request_id))

    def read_event(db, ctx, action, target_id=None):
        assert_context(db, ctx)
        db.add(
            AuditEvent(
                actor_kind=ctx.kind,
                actor_user_id=ctx.user_id,
                action=action,
                resource_ref="/api/v1/approval-requests"
                if action.startswith("approval.")
                else "/api/v1/scope-change-batches",
                target_id=target_id,
                request_id=ctx.request_id,
                result="read",
            )
        )
        try:
            db.commit()
        except SQLAlchemyError as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Audit storage is unavailable.") from exc
        assert_context(db, ctx)

    def result(db, op, actor_id, request, *, created=False):
        ctx = context(db, actor_id, request)
        req = resource(db, ApprovalRequest, op.target_id)
        doc = resource(db, Document, req.document_id)
        resource_view = (
            approvals.view(db, settings, ctx, req)
            if approvals.visible_targets(db, settings, ctx, req, doc)
            else None
        )
        data = ApprovalCommandResult(**operation_view(op).model_dump(), resource=resource_view)
        if op.state == "failed":
            raise ApiError(
                409,
                op.safe_error,
                "The review basis changed; reload the request.",
                {"operation_id": op.id},
            )
        return JSONResponse(
            status_code=201 if created else 200,
            content=data.model_dump(mode="json"),
            headers={"ETag": etag(req.revision)},
        )

    @router.post(
        "/documents/{document_id}/approval-requests",
        response_model=ApprovalCommandResult,
        status_code=201,
    )
    def submit(
        document_id: UUID,
        payload: ApprovalCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = approvals.submit(
            db, settings, context(db, actor_id, request), str(document_id), payload, key, if_match
        )
        return result(db, op, actor_id, request, created=True)

    @router.get("/approval-requests", response_model=Page[ApprovalView])
    def queue(query: Annotated[ApprovalQuery, Query()], request: Request, actor_id: Actor, db: DB):
        ctx = scope_batches.require_employee(db, actor_id, str(request.state.request_id))
        workspaces.authorize(ctx, query)
        stamp = {
            "actor": actor_id,
            "revision": ctx.revision,
            "collection": "approval_requests",
            "query": query.model_dump(mode="json", exclude={"cursor"}),
        }
        last = decode_cursor(settings, query.cursor, stamp) if query.cursor else None
        rows = []
        for req in db.scalars(select(ApprovalRequest).order_by(ApprovalRequest.id)):
            doc = resource(db, Document, req.document_id)
            if query.mode == "submitted":
                permitted = req.submitted_by == actor_id and approvals.visible_targets(
                    db, settings, ctx, req, doc
                )
                permitted = permitted and any(
                    workspaces.review_matches(db, ctx, query, req, doc, t)
                    for t in approvals.visible_targets(db, settings, ctx, req, doc)
                )
            else:
                permitted = any(
                    approvals.can_review(db, settings, ctx, req, doc, t)
                    and workspaces.review_matches(db, ctx, query, req, doc, t)
                    for t in approvals.targets(db, req.id)
                )
            if permitted:
                presented = approvals.view(db, settings, ctx, req)
                if (not query.state or presented.state == query.state) and (
                    not last or req.id > last
                ):
                    rows.append(presented)
        more = len(rows) > query.limit
        rows = rows[: query.limit]
        read_event(db, ctx, "approval.queue_read")
        return {
            "items": rows,
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**stamp, "last_id": str(rows[-1].id)})
            if more
            else None,
        }

    @router.get("/approval-requests/{approval_id}", response_model=ApprovalView)
    def detail(approval_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        req, _ = approvals.require_request(db, settings, ctx, str(approval_id))
        data = approvals.view(db, settings, ctx, req)
        read_event(db, ctx, "approval.detail_read", req.id)
        response.headers["ETag"] = etag(req.revision)
        return data

    @router.post("/approval-requests/{approval_id}/decisions", response_model=ApprovalCommandResult)
    def decide(
        approval_id: UUID,
        payload: ApprovalDecisionCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = approvals.decide(
            db, settings, context(db, actor_id, request), str(approval_id), payload, key, if_match
        )
        return result(db, op, actor_id, request)

    @router.post("/approval-requests/{approval_id}/withdraw", response_model=ApprovalCommandResult)
    def withdraw(
        approval_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = approvals.withdraw(
            db, settings, context(db, actor_id, request), str(approval_id), payload, key, if_match
        )
        return result(db, op, actor_id, request)

    @router.post("/scope-change-batches", response_model=ScopeBatchCommandResult, status_code=202)
    def batch_create(
        payload: ScopeBatchCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        ctx = context(db, actor_id, request)
        op, batch = scope_batches.create(db, settings, ctx, payload, key)
        return ScopeBatchCommandResult(
            **operation_view(op).model_dump(),
            resource=scope_batches.view(db, settings, context(db, actor_id, request), batch),
        )

    @router.get("/scope-change-batches/{batch_id}", response_model=ScopeBatchView)
    def batch_detail(batch_id: UUID, request: Request, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        batch = scope_batches.require_batch(db, settings, ctx, str(batch_id))
        data = scope_batches.view(db, settings, ctx, batch)
        read_event(db, ctx, "scope_batch.detail_read", batch.id)
        return data

    @router.post(
        "/scope-change-batches/{batch_id}/decisions", response_model=ScopeBatchCommandResult
    )
    def batch_decide(
        batch_id: UUID,
        payload: ScopeBatchDecision,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        ctx = context(db, actor_id, request)
        op, batch, outcomes = scope_batches.decide(db, settings, ctx, str(batch_id), payload, key)
        return ScopeBatchCommandResult(
            **operation_view(op).model_dump(),
            resource=scope_batches.view(
                db, settings, context(db, actor_id, request), batch, outcomes
            )
            if scope_batches.visible_items(db, settings, context(db, actor_id, request), batch)
            else None,
        )
