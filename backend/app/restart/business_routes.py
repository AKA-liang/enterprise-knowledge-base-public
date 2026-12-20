from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import business, sources
from app.restart.business_schemas import (
    BusinessCommandResult,
    BusinessGrants,
    BusinessObjectView,
    BusinessPolicy,
    BusinessTypeView,
    CustomerFields,
    CustomerFieldsView,
    RecordPage,
    RecordQuery,
    RecordView,
    SourceAccepted,
    SourceConnectionView,
    SourceEvent,
    SyncRunView,
)
from app.restart.commands import (
    begin_command,
    check_etag,
    decode_cursor,
    encode_cursor,
    etag,
    operation_view,
    record_result,
)
from app.restart.context import assert_context, current_context
from app.restart.models import AuditEvent, now
from app.restart.schemas import Page, StrictModel
from app.restart.service import resource
from app.restart.source_models import (
    BusinessGrant,
    BusinessObject,
    BusinessProcessingPolicy,
    BusinessType,
    CustomerFieldPolicy,
    RecordSnapshot,
    SourceConnection,
    SourceIdentity,
    SourceSyncRun,
)


def install_business_routes(router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]

    def context(db, actor, request):
        return current_context(db, actor, str(request.state.request_id))

    def read(db, ctx, action, target=None):
        assert_context(db, ctx)
        db.add(
            AuditEvent(
                actor_kind=ctx.kind,
                actor_user_id=ctx.user_id,
                action=action,
                resource_ref=action,
                target_id=target,
                request_id=ctx.request_id,
                result="read",
            )
        )
        db.commit()
        assert_context(db, ctx)

    def page(db, ctx, rows, collection, limit, cursor, present):
        basis = {
            "actor": ctx.user_id,
            "revision": ctx.revision,
            "collection": collection,
            "limit": limit,
        }
        after = decode_cursor(settings, cursor, basis) if cursor else None
        rows = sorted([r for r in rows if not after or r.id > after], key=lambda r: r.id)
        more, chosen = len(rows) > limit, rows[:limit]
        result = {
            "items": [present(r) for r in chosen],
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**basis, "last_id": chosen[-1].id})
            if more
            else None,
        }
        read(db, ctx, collection)
        return result

    @router.post("/business/record-queries", response_model=RecordPage)
    def query(payload: RecordQuery, actor: Actor, request: Request, db: DB):
        ctx = context(db, actor, request)
        result = business.query(db, settings, ctx, payload)
        read(db, ctx, "business.records.read")
        return result

    @router.post("/business/references/{record_ref}/resolve", response_model=RecordView)
    def resolve(record_ref: UUID, actor: Actor, request: Request, db: DB):
        ctx = context(db, actor, request)
        result = business.project(db, settings, ctx, resource(db, RecordSnapshot, str(record_ref)))
        read(db, ctx, "business.reference.read", str(record_ref))
        return result

    @router.get("/business/objects", response_model=Page[BusinessObjectView])
    def objects(
        actor: Actor,
        request: Request,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        ctx = business.require_admin(db, context(db, actor, request))
        return page(
            db,
            ctx,
            db.scalars(select(BusinessObject)),
            "business.objects.read",
            limit,
            cursor,
            lambda r: business.object_view(db, r),
        )

    @router.get("/business/object-types", response_model=Page[BusinessTypeView])
    def types(
        actor: Actor,
        request: Request,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        ctx = business.require_admin(db, context(db, actor, request))
        return page(
            db,
            ctx,
            db.scalars(select(BusinessType)),
            "business.types.read",
            limit,
            cursor,
            lambda r: BusinessTypeView.model_validate(r, from_attributes=True),
        )

    @router.get(
        "/business/object-types/{type_id}/customer-fields", response_model=CustomerFieldsView
    )
    def fields(type_id: UUID, actor: Actor, request: Request, response: Response, db: DB):
        ctx = business.require_admin(db, context(db, actor, request))
        result = business.fields_view(db, resource(db, BusinessType, str(type_id)))
        response.headers["ETag"] = etag(result.revision)
        read(db, ctx, "business.fields.read", str(type_id))
        return result

    def command(db, actor, request, key, match, payload, target_id, mode):
        path = str(request.url.path)
        ctx = context(db, actor, request)
        op, replay = begin_command(
            db,
            settings,
            actor_id=actor,
            method=request.method,
            resource=path,
            key=key,
            payload=payload,
            action="business." + mode,
            request_id=ctx.request_id,
            authorize=lambda: business.require_admin(db, ctx),
        )
        obj = None
        if mode == "fields":
            typ = resource(db, BusinessType, target_id)
            row = db.get(CustomerFieldPolicy, typ.id)
            revision = row.revision if row else 0
        else:
            obj = resource(db, BusinessObject, target_id)
            revision = obj.revision
        if not replay:
            check_etag(match, revision)
            before, after = None, None
            if mode == "fields":
                if not set(payload.allowed_field_codes) <= set(typ.field_registry):
                    raise ApiError(
                        400, "BUSINESS_FIELD_FORBIDDEN", "Only registered fields can be allowed."
                    )
                before, after = (
                    row.allowed_field_codes if row else [],
                    sorted(set(payload.allowed_field_codes)),
                )
                if row is None:
                    row = CustomerFieldPolicy(
                        type_id=typ.id, allowed_field_codes=after, changed_by=actor
                    )
                    db.add(row)
                else:
                    row.allowed_field_codes, row.revision, row.changed_by = (
                        after,
                        row.revision + 1,
                        actor,
                    )
            elif mode == "grants":
                old = list(
                    db.scalars(
                        select(BusinessGrant).where(
                            BusinessGrant.object_id == obj.id, BusinessGrant.state == "active"
                        )
                    )
                )
                before = [{"kind": g.target_kind, "id": g.target_id} for g in old]
                after = payload.model_dump(mode="json")["targets"]
                if not all(
                    business.target_valid(db, t.kind, str(t.id) if t.id else None)
                    for t in payload.targets
                ):
                    raise ApiError(409, "TARGET_INVALID", "An authorization target is unavailable.")
                for g in old:
                    g.state, g.revision = "revoked", g.revision + 1
                for t in payload.targets:
                    db.add(
                        BusinessGrant(
                            object_id=obj.id,
                            target_kind=t.kind,
                            target_id=str(t.id) if t.id else None,
                            changed_by=actor,
                        )
                    )
                obj.authorization_revision += 1
            elif mode == "policy":
                row = db.get(BusinessProcessingPolicy, obj.id)
                before, after = (
                    row.external_processing_forbidden,
                    payload.external_processing_forbidden,
                )
                row.external_processing_forbidden, row.revision, row.changed_by = (
                    after,
                    row.revision + 1,
                    actor,
                )
            else:
                identity = db.get(SourceIdentity, obj.identity_id, populate_existing=True)
                if (
                    obj.query_state != "pending_restore"
                    or identity.source_state != "active"
                    or not obj.current_snapshot_id
                ):
                    raise ApiError(
                        409,
                        "BUSINESS_RESTORE_NOT_READY",
                        "A newly valid original snapshot must be ready.",
                    )
                obj.query_state = "available"
                run = db.get(SourceSyncRun, db.get(RecordSnapshot, obj.current_snapshot_id).run_id)
                run.effective_at, identity.last_effective_at = now(), now()
                sources.finish(db, run, "effective")
            if obj:
                obj.revision += 1
            db.flush()
            op.target_id, op.state, op.phase = target_id, "applied", mode
            record_result(
                db,
                op,
                aggregate_kind="business_object" if obj else "business_type",
                revision=obj.revision if obj else row.revision,
                result="applied",
            )
            if mode in {"fields", "grants", "policy"}:
                db.add(
                    AuditEvent(
                        actor_kind="employee",
                        actor_user_id=actor,
                        action="business." + mode + ".changed",
                        resource_ref=path,
                        target_id=target_id,
                        operation_id=op.id,
                        request_id=ctx.request_id,
                        result="applied",
                        safe_details={"before": before, "after": after},
                    )
                )
            db.commit()
        business.require_admin(db, context(db, actor, request))
        result = business.object_view(db, obj) if obj else business.fields_view(db, typ)
        return BusinessCommandResult(operation=operation_view(op), resource=result)

    @router.put("/business/objects/{object_id}/grants", response_model=BusinessCommandResult)
    def grants(
        object_id: UUID,
        payload: BusinessGrants,
        actor: Actor,
        request: Request,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        return command(db, actor, request, key, match, payload, str(object_id), "grants")

    @router.put(
        "/business/object-types/{type_id}/customer-fields", response_model=BusinessCommandResult
    )
    def change_fields(
        type_id: UUID,
        payload: CustomerFields,
        actor: Actor,
        request: Request,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        return command(db, actor, request, key, match, payload, str(type_id), "fields")

    @router.patch(
        "/business/objects/{object_id}/processing-policy", response_model=BusinessCommandResult
    )
    def policy(
        object_id: UUID,
        payload: BusinessPolicy,
        actor: Actor,
        request: Request,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        return command(db, actor, request, key, match, payload, str(object_id), "policy")

    @router.post(
        "/business/objects/{object_id}/query-restorations", response_model=BusinessCommandResult
    )
    def restore(
        object_id: UUID,
        payload: StrictModel,
        actor: Actor,
        request: Request,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        return command(db, actor, request, key, match, payload, str(object_id), "restore")

    bearer = HTTPBearer(auto_error=False)

    def supplied_login(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if "Authorization" in request.headers or "X-Dev-Subject" in request.headers:
            get_actor(request, db, credentials)

    @router.post(
        "/internal/source-events",
        response_model=SourceAccepted,
        status_code=202,
        dependencies=[Depends(supplied_login)],
    )
    def source_event(
        payload: SourceEvent,
        request: Request,
        db: DB,
        token: Annotated[str | None, Header(alias="X-Source-Token")] = None,
        key: Key = None,
    ):
        return sources.accept(db, settings, payload, token, key, str(request.state.request_id))

    @router.get("/source-connections", response_model=Page[SourceConnectionView])
    def connections(
        actor: Actor,
        request: Request,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        ctx = business.require_admin(db, context(db, actor, request))
        return page(
            db,
            ctx,
            db.scalars(select(SourceConnection)),
            "sources.connections.read",
            limit,
            cursor,
            lambda r: SourceConnectionView.model_validate(r, from_attributes=True),
        )

    @router.get("/source-sync-runs", response_model=Page[SyncRunView])
    def syncs(
        actor: Actor,
        request: Request,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        ctx = business.require_admin(db, context(db, actor, request))
        return page(
            db,
            ctx,
            db.scalars(select(SourceSyncRun)),
            "sources.runs.read",
            limit,
            cursor,
            lambda r: sources.view(db, r),
        )

    @router.get("/source-sync-runs/{sync_id}", response_model=SyncRunView)
    def sync(sync_id: UUID, actor: Actor, request: Request, response: Response, db: DB):
        ctx = business.require_admin(db, context(db, actor, request))
        result = sources.view(db, resource(db, SourceSyncRun, str(sync_id)))
        response.headers["ETag"] = etag(result.revision)
        read(db, ctx, "sources.run.read", str(sync_id))
        return result

    @router.post("/source-sync-runs/{sync_id}/retry", response_model=SyncRunView)
    def retry(
        sync_id: UUID,
        payload: StrictModel,
        actor: Actor,
        request: Request,
        db: DB,
        key: Key = None,
        match: Match = None,
    ):
        ctx = context(db, actor, request)
        op, replay = begin_command(
            db,
            settings,
            actor_id=actor,
            method="POST",
            resource=str(request.url.path),
            key=key,
            payload=payload,
            action="source.retry",
            request_id=ctx.request_id,
            authorize=lambda: business.require_admin(db, ctx),
        )
        row = resource(db, SourceSyncRun, str(sync_id))
        if not replay:
            check_etag(match, row.revision)
            sources.retry(db, row)
            op.target_id, op.state, op.phase = row.id, "applied", "retry_queued"
            record_result(
                db, op, aggregate_kind="source_sync_run", revision=row.revision, result="accepted"
            )
            db.commit()
        business.require_admin(db, context(db, actor, request))
        return sources.view(db, row)
