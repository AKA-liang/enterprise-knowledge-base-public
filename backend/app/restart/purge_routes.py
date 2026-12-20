from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart import audit, documents, purge
from app.restart.audit_schemas import LogQuery
from app.restart.commands import (
    begin_command,
    decode_cursor,
    encode_cursor,
    operation_view,
    record_result,
)
from app.restart.context import current_context
from app.restart.customer_schemas import EmptyCommand
from app.restart.database import lock_installation
from app.restart.models import (
    Document,
    IsolationPlan,
    MaintenanceHandover,
    ManagedBackup,
    PersonalPurge,
    RecoveryRun,
)
from app.restart.purge_schemas import (
    BackupView,
    HandoverView,
    IsolationView,
    PrivatePurgeCreate,
    PurgeCommandResult,
    PurgeQuery,
    PurgeView,
    RecoveryView,
)
from app.restart.schemas import Page


def install_purge_routes(router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]

    def context(db, actor, request):
        lock_installation(db)
        return current_context(db, actor, str(request.state.request_id))

    def required(db, ctx, identity):
        row = db.get(PersonalPurge, identity)
        if row is None or not purge.allowed(db, ctx, row):
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
        return row

    def page(db, ctx, query, rows, category, presenter):
        stamp = {
            "actor": ctx.user_id,
            "revision": ctx.revision,
            "category": category,
            "limit": query.limit,
        }
        last = decode_cursor(settings, query.cursor, stamp) if query.cursor else None
        rows = sorted(
            [r for r in rows if last is None or str(r.id) > last], key=lambda r: str(r.id)
        )
        more, rows = len(rows) > query.limit, rows[: query.limit]
        result = {
            "items": [presenter(r) for r in rows],
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**stamp, "last_id": rows[-1].id})
            if more
            else None,
        }
        audit.access_event(db, ctx, category, LogQuery(), len(rows))
        db.commit()
        return result

    @router.get("/my/purge-results", response_model=Page[PurgeView])
    def own_results(
        query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        ctx = context(db, actor_id, request)
        if ctx.kind != "employee":
            raise ApiError(403, "ACTION_FORBIDDEN", "Personal results require an employee account.")
        rows = list(db.scalars(select(PersonalPurge).where(PersonalPurge.owner_id == actor_id)))
        return page(db, ctx, query, rows, "own_purge", lambda row: purge.view(db, row))

    @router.get("/admin/purge-operations", response_model=Page[PurgeView])
    def purge_operations(
        query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        ctx = context(db, actor_id, request)
        audit.require_system(ctx)
        return page(
            db,
            ctx,
            query,
            list(db.scalars(select(PersonalPurge))),
            "purge_operations",
            lambda row: purge.view(db, row),
        )

    @router.get("/purge-operations/{purge_id}", response_model=PurgeView)
    def get_purge(purge_id: UUID, request: Request, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        row = required(db, ctx, str(purge_id))
        result = purge.view(db, row)
        audit.access_event(db, ctx, "purge_operations", LogQuery(), 1)
        db.commit()
        return result

    def command_result(db, op, actor_id, request):
        try:
            # Replay also holds the acceptance lock. Release it before the
            # independent cleanup transaction reacquires the same DB row.
            db.commit()
            purge.run_purge(factory, settings, op.target_id)
        except SQLAlchemyError as exc:
            raise ApiError(
                503,
                "DEPENDENCY_UNAVAILABLE",
                "The purge receipt could not be refreshed.",
                details={"operation_id": op.id},
            ) from exc
        db.expire_all()
        ctx = context(db, actor_id, request)
        row = required(db, ctx, op.target_id)
        return PurgeCommandResult(**operation_view(op).model_dump(), purge=purge.view(db, row))

    @router.post(
        "/documents/{document_id}/private-purge", response_model=PurgeCommandResult, status_code=202
    )
    def private_purge(
        document_id: UUID,
        payload: PrivatePurgeCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = purge.request_purge(
            db,
            settings,
            actor_id,
            str(request.state.request_id),
            str(document_id),
            payload,
            key,
            if_match,
        )
        return command_result(db, op, actor_id, request)

    @router.post(
        "/purge-operations/{purge_id}/retry", response_model=PurgeCommandResult, status_code=202
    )
    def retry_purge(
        purge_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        def authorize():
            required(
                db, current_context(db, actor_id, str(request.state.request_id)), str(purge_id)
            )

        op, replay = begin_command(
            db,
            settings,
            actor_id=actor_id,
            method="POST",
            resource=f"/api/v1/purge-operations/{purge_id}/retry",
            key=key,
            payload=payload,
            action="personal_purge.retry",
            request_id=str(request.state.request_id),
            authorize=authorize,
        )
        if not replay:
            row = db.get(PersonalPurge, str(purge_id))
            op.target_id, op.state, op.phase = row.id, "pending", "runtime_cleanup"
            record_result(
                db, op, aggregate_kind="personal_purge", revision=row.revision, result="accepted"
            )
            db.commit()
        return command_result(db, op, actor_id, request)

    @router.get("/admin/personal-isolation-plans", response_model=Page[IsolationView])
    def plans(query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        audit.require_system(ctx)
        return page(
            db,
            ctx,
            query,
            list(db.scalars(select(IsolationPlan))),
            "isolation",
            lambda row: IsolationView.model_validate(row, from_attributes=True),
        )

    @router.get("/maintenance-handovers", response_model=Page[HandoverView])
    def handovers(query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        if not (ctx.has_role("company_knowledge_admin") or audit.own_departments(ctx)):
            raise ApiError(403, "ACTION_FORBIDDEN", "Current knowledge administration is required.")
        rows = [
            row
            for row in db.scalars(select(MaintenanceHandover))
            if documents.responsible_admin(db, ctx, db.get(Document, row.document_id))
        ]

        def present(row):
            doc = db.get(Document, row.document_id)
            return HandoverView(
                id=row.id,
                document_id=doc.id,
                title=documents.view(db, settings, ctx, doc).title,
                former_maintainer_id=row.former_maintainer_id,
                state=row.state,
                assigned_to=row.assigned_to,
                document_revision=doc.revision,
            )

        return page(db, ctx, query, rows, "handovers", present)

    @router.get("/admin/managed-backups", response_model=Page[BackupView])
    def backups(query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB):
        ctx = context(db, actor_id, request)
        audit.require_system(ctx)
        from app.restart.backups import sync_catalog

        sync_catalog(db, settings)
        db.flush()
        return page(
            db,
            ctx,
            query,
            list(db.scalars(select(ManagedBackup))),
            "backups",
            lambda row: BackupView.model_validate(row, from_attributes=True),
        )

    @router.get("/admin/recovery-runs", response_model=Page[RecoveryView])
    def recovery_runs(
        query: Annotated[PurgeQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        ctx = context(db, actor_id, request)
        audit.require_system(ctx)
        return page(
            db,
            ctx,
            query,
            list(db.scalars(select(RecoveryRun))),
            "recovery",
            lambda row: RecoveryView.model_validate(row, from_attributes=True),
        )
