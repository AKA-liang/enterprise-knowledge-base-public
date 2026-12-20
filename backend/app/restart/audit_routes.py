from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart import audit, retention
from app.restart.audit_schemas import (
    AuditCommandResult,
    CleanupView,
    LogPage,
    LogQuery,
    RetentionSet,
    RetentionView,
    SecurityGrantSet,
    SecurityGrantView,
    SecurityPage,
    SecurityQuery,
)
from app.restart.commands import etag, operation_view
from app.restart.context import current_context
from app.restart.customer_schemas import EmptyCommand
from app.restart.database import lock_installation
from app.restart.models import SecurityCleanup


def install_audit_routes(router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]

    def ctx(db, actor, request):
        return current_context(db, actor, str(request.state.request_id))

    def read_admin(db, actor, request, category):
        lock_installation(db)
        context = ctx(db, actor, request)
        audit.require_system(context)
        audit.access_event(db, context, category, LogQuery(), 1)
        return context

    @router.get("/documents/{document_id}/events", response_model=LogPage)
    def document_events(
        document_id: UUID,
        query: Annotated[LogQuery, Query()],
        request: Request,
        actor_id: Actor,
        db: DB,
    ):
        return audit.logs(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            "document",
            query,
            str(document_id),
        )

    @router.get("/governance-events", response_model=LogPage)
    def governance_events(
        query: Annotated[LogQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        return audit.logs(
            db, settings, actor_id, str(request.state.request_id), "governance", query
        )

    @router.get("/admin/operations-audit", response_model=LogPage)
    def operations_events(
        query: Annotated[LogQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        return audit.logs(
            db, settings, actor_id, str(request.state.request_id), "operations", query
        )

    @router.get("/security-events", response_model=SecurityPage)
    def security_events(
        query: Annotated[SecurityQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        return audit.security_logs(db, settings, actor_id, str(request.state.request_id), query)

    @router.get("/admin/security-log-view-grants/{user_id}", response_model=SecurityGrantView)
    def security_grant(
        user_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB
    ):
        read_admin(db, actor_id, request, "security_grants")
        result = retention.grant_view(db, str(user_id))
        db.commit()
        response.headers["ETag"] = etag(result.revision)
        return result

    @router.put("/admin/security-log-view-grants/{user_id}", response_model=AuditCommandResult)
    def set_security_grant(
        user_id: UUID,
        payload: SecurityGrantSet,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = retention.set_grant(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(user_id),
            payload,
            key,
            if_match,
        )
        audit.require_system(ctx(db, actor_id, request))
        return AuditCommandResult(
            **operation_view(op).model_dump(), grant=retention.grant_view(db, str(user_id))
        )

    @router.get("/admin/retention-policies/visitor-security", response_model=RetentionView)
    def get_retention(request: Request, response: Response, actor_id: Actor, db: DB):
        read_admin(db, actor_id, request, "security_retention")
        result = retention.policy_view(db)
        db.commit()
        response.headers["ETag"] = etag(result.revision)
        return result

    def cleanup_result(db, op, actor_id, request):
        try:
            retention.attempt_cleanup(factory, op.target_id)
        except SQLAlchemyError as exc:
            raise ApiError(
                503,
                "DEPENDENCY_UNAVAILABLE",
                "Cleanup receipt is unavailable.",
                details={"operation_id": op.id},
            ) from exc
        db.expire_all()
        audit.require_system(ctx(db, actor_id, request))
        job = db.get(SecurityCleanup, op.target_id, populate_existing=True)
        return AuditCommandResult(
            **operation_view(op).model_dump(),
            policy=retention.policy_view(db),
            cleanup=retention.cleanup_view(job),
        )

    @router.put("/admin/retention-policies/visitor-security", response_model=AuditCommandResult)
    def set_retention(
        payload: RetentionSet,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = retention.change_policy(
            db, settings, actor_id, str(request.state.request_id), payload, key, if_match
        )
        return cleanup_result(db, op, actor_id, request)

    @router.post(
        "/admin/retention-policies/visitor-security/cleanup", response_model=AuditCommandResult
    )
    def cleanup_now(
        payload: EmptyCommand, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        op = retention.request_cleanup(
            db, settings, actor_id, str(request.state.request_id), payload, key
        )
        return cleanup_result(db, op, actor_id, request)

    @router.get("/admin/security-cleanups/{cleanup_id}", response_model=CleanupView)
    def get_cleanup(cleanup_id: UUID, request: Request, actor_id: Actor, db: DB):
        read_admin(db, actor_id, request, "security_cleanup")
        row = db.get(SecurityCleanup, str(cleanup_id))
        if row is None:
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
        result = retention.cleanup_view(row)
        db.commit()
        return result

    @router.post("/admin/security-cleanups/{cleanup_id}/retry", response_model=AuditCommandResult)
    def retry_cleanup(
        cleanup_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        op = retention.request_cleanup(
            db, settings, actor_id, str(request.state.request_id), payload, key, str(cleanup_id)
        )
        return cleanup_result(db, op, actor_id, request)
