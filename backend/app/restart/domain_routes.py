from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart import customers, documents, service, workspaces
from app.restart.commands import decode_cursor, encode_cursor, etag, operation_view
from app.restart.context import (
    assert_context,
    current_context,
    visitor_context,
)
from app.restart.customer_schemas import (
    CustomerCommandResult,
    CustomerRegistration,
    CustomerUnitCreate,
    CustomerUnitPatch,
    CustomerUnitQuery,
    CustomerUnitView,
    EmptyCommand,
    MembershipDecision,
    MembershipRequestCreate,
    MembershipRequestQuery,
    MembershipRequestView,
    VisitorSessionView,
)
from app.restart.document_schemas import (
    DocumentCommandResult,
    DocumentQuery,
    DocumentView,
    DocumentWorklistQuery,
    MaintainerOption,
    MaintenanceAssignment,
    ProcessingPolicyPatch,
    PublicDocumentView,
    RedactedLinkCreate,
    ReviewNoticeView,
    VersionView,
)
from app.restart.models import (
    AuditEvent,
    CustomerMembership,
    CustomerMembershipRequest,
    CustomerUnit,
    Document,
    DocumentVersion,
    Operation,
    RedactedDocumentLink,
    ReviewNotice,
    User,
)
from app.restart.schemas import OperationView, Page
from app.restart.security import require_admin
from app.restart.visitors import COOKIE, create_session, find_session, public_slot


def unit_view(row):
    return CustomerUnitView.model_validate(row, from_attributes=True)


def request_view(db, row):
    approved_unit_id = None
    if row.state == "approved" and row.decided_at:
        approved_unit_id = db.scalar(
            select(CustomerMembership.unit_id).where(
                CustomerMembership.customer_user_id == row.customer_user_id,
                CustomerMembership.valid_from <= row.decided_at,
                CustomerMembership.valid_to.is_(None)
                | (CustomerMembership.valid_to > row.decided_at),
            )
        )
    return MembershipRequestView.model_validate(row, from_attributes=True).model_copy(
        update={"approved_unit_id": UUID(approved_unit_id) if approved_unit_id else None}
    )


def install_domain_routes(app, router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]
    bearer = HTTPBearer(auto_error=False)

    def supplied_login(request, db, credentials):
        if "Authorization" in request.headers or "X-Dev-Subject" in request.headers:
            get_actor(request, db, credentials)

    def public_actor(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        supplied_login(request, db, credentials)
        session = find_session(db, settings, request.cookies.get(COOKIE))
        request.state.actor_kind = "visitor"
        request.state.actor_id = None
        request.state.visitor_session_id = session.id
        context = visitor_context(db, session.id, str(request.state.request_id))
        with public_slot(factory, settings, session.id):
            yield context

    Public = Annotated[object, Depends(public_actor, scope="function")]

    def ctx(db, actor_id, request):
        return current_context(db, actor_id, str(request.state.request_id))

    def read_event(db, context, action, resource_ref, target_id=None):
        assert_context(db, context)
        db.add(
            AuditEvent(
                actor_kind=context.kind,
                actor_user_id=context.user_id,
                visitor_session_id=context.visitor_session_id,
                action=action,
                resource_ref=resource_ref,
                target_id=target_id,
                request_id=context.request_id,
                result="read",
            )
        )
        try:
            db.commit()
        except SQLAlchemyError as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Audit storage is unavailable.") from exc
        assert_context(db, context)

    def page(db, rows, query, context, collection, presenter):
        assert_context(db, context)
        stamp = {
            "actor": context.user_id or context.visitor_session_id,
            "revision": context.revision,
            "collection": collection,
            "query": query.model_dump(mode="json", exclude={"cursor"}),
        }
        last = decode_cursor(settings, query.cursor, stamp) if query.cursor else None
        rows = sorted(
            (r for r in rows if last is None or str(r.id) > last), key=lambda r: str(r.id)
        )
        more, rows = len(rows) > query.limit, rows[: query.limit]
        views = [presenter(row) for row in rows]
        assert_context(db, context)
        return {
            "items": views,
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**stamp, "last_id": str(rows[-1].id)})
            if more
            else None,
        }

    def command(
        db,
        request,
        actor_id,
        key,
        payload,
        action,
        model,
        target_id,
        if_match,
        mutate,
        authorize=None,
        kind=None,
    ):
        route = request.scope["route"].path
        for name, value in request.path_params.items():
            route = route.replace("{" + name + "}", str(UUID(str(value))))
        return service.local_command(
            db,
            settings,
            actor_id=actor_id,
            method=request.method,
            route=route,
            key=key,
            payload=payload,
            action=action,
            request_id=str(request.state.request_id),
            model=model,
            target_id=target_id,
            if_match=if_match,
            mutate=mutate,
            authorize=authorize,
            aggregate_kind=kind,
        )

    def customer_result(db, op, *, created=False):
        model = (
            CustomerUnit if op.action.startswith("customer_unit.") else CustomerMembershipRequest
        )
        row = db.get(model, op.target_id, populate_existing=True)
        result = CustomerCommandResult(
            **operation_view(op).model_dump(),
            resource=(unit_view(row) if model is CustomerUnit else request_view(db, row))
            if row
            else None,
        )
        return JSONResponse(
            status_code=201 if created else 200,
            content=result.model_dump(mode="json"),
            headers={"ETag": etag(row.revision)} if row else {},
        )

    @router.post(
        "/public/sessions",
        response_model=VisitorSessionView,
        status_code=201,
    )
    def visitor_session(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        supplied_login(request, db, credentials)
        request.state.actor_kind, request.state.actor_id = "visitor", None
        with public_slot(factory, settings):
            row, token = create_session(db, settings)
            request.state.visitor_session_id = row.id
            response = JSONResponse(
                status_code=201,
                content=VisitorSessionView(
                    session_id=row.id,
                    request_id=request.state.request_id,
                    expires_at=row.expires_at,
                    capabilities=["public.metadata.read"],
                ).model_dump(mode="json"),
            )
            response.set_cookie(
                COOKIE,
                token,
                max_age=settings.visitor_session_seconds,
                httponly=True,
                secure=settings.environment not in {"local", "test"},
                samesite="lax",
                path="/api/v1",
            )
            return response

    @router.post(
        "/customer-registrations",
        response_model=OperationView,
        status_code=201,
        responses={202: {"model": OperationView}, 200: {"model": OperationView}},
    )
    def registration(
        payload: CustomerRegistration, request: Request, context: Public, db: DB, key: Key = None
    ):
        op = customers.register(
            db, settings, app.state.provider, context, payload, key, str(request.state.request_id)
        )
        result = operation_view(op).model_copy(
            update={"status_url": f"/api/v1/customer-registrations/{op.id}"}
        )
        return JSONResponse(
            status_code=202
            if op.state in {"pending", "pending_reconciliation"}
            else (201 if op.state == "applied" else 200),
            content=result.model_dump(mode="json"),
        )

    @router.get("/customer-registrations/{operation_id}", response_model=OperationView)
    def registration_result(operation_id: UUID, context: Public, db: DB):
        op = service.resource(db, Operation, str(operation_id))
        if (
            op.action != "registration.create"
            or op.actor_key != f"visitor:{context.visitor_session_id}"
        ):
            documents.unavailable()
        assert_context(db, context)
        return operation_view(op).model_copy(
            update={"status_url": f"/api/v1/customer-registrations/{op.id}"}
        )

    @router.get("/admin/customer-units", response_model=Page[CustomerUnitView])
    def units(
        query: Annotated[CustomerUnitQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        require_admin(db, actor_id)
        statement = select(CustomerUnit)
        if query.status:
            statement = statement.where(CustomerUnit.status == query.status)
        if query.search:
            statement = statement.where(CustomerUnit.name.contains(query.search, autoescape=True))
        result = page(
            db,
            list(db.scalars(statement)),
            query,
            ctx(db, actor_id, request),
            "customer_units",
            unit_view,
        )
        require_admin(db, actor_id)
        return result

    @router.get("/admin/customer-units/{unit_id}", response_model=CustomerUnitView)
    def unit(unit_id: UUID, response: Response, actor_id: Actor, db: DB):
        require_admin(db, actor_id)
        row = service.resource(db, CustomerUnit, str(unit_id))
        response.headers["ETag"] = etag(row.revision)
        return unit_view(row)

    @router.post("/admin/customer-units", response_model=CustomerCommandResult, status_code=201)
    def unit_create(
        payload: CustomerUnitCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_unit.create",
            CustomerUnit,
            None,
            None,
            lambda _: customers.create_unit(db, payload),
            kind="customer_unit",
        )
        return customer_result(db, op, created=True)

    @router.patch("/admin/customer-units/{unit_id}", response_model=CustomerCommandResult)
    def unit_patch(
        unit_id: UUID,
        payload: CustomerUnitPatch,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_unit.patch",
            CustomerUnit,
            str(unit_id),
            if_match,
            lambda row: customers.patch_unit(db, row, payload),
            kind="customer_unit",
        )
        return customer_result(db, op)

    def membership_listing(db, actor_id, request, query, admin):
        require_admin(db, actor_id) if admin else customers.require_customer(db, actor_id)
        statement = select(CustomerMembershipRequest)
        if not admin:
            statement = statement.where(CustomerMembershipRequest.customer_user_id == actor_id)
        if query.state:
            statement = statement.where(CustomerMembershipRequest.state == query.state)
        result = page(
            db,
            list(db.scalars(statement)),
            query,
            ctx(db, actor_id, request),
            "admin_memberships" if admin else "own_memberships",
            lambda row: request_view(db, row),
        )
        if admin:
            require_admin(db, actor_id)
            db.add(
                AuditEvent(
                    actor_kind="employee",
                    actor_user_id=actor_id,
                    action="customer_membership.list",
                    resource_ref="/api/v1/admin/customer-membership-requests",
                    request_id=str(request.state.request_id),
                    result="read",
                )
            )
            db.commit()
        return result

    @router.get("/admin/customer-membership-requests", response_model=Page[MembershipRequestView])
    def admin_requests(
        query: Annotated[MembershipRequestQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        return membership_listing(db, actor_id, request, query, True)

    @router.get("/customer-membership-requests", response_model=Page[MembershipRequestView])
    def own_requests(
        query: Annotated[MembershipRequestQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        return membership_listing(db, actor_id, request, query, False)

    @router.post(
        "/customer-membership-requests", response_model=CustomerCommandResult, status_code=201
    )
    def request_create(
        payload: MembershipRequestCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_membership.create",
            CustomerMembershipRequest,
            None,
            None,
            lambda _: customers.create_request(db, actor_id, payload),
            authorize=lambda: customers.require_customer(db, actor_id),
            kind="customer_membership_request",
        )
        return customer_result(db, op, created=True)

    @router.post(
        "/admin/accounts/{account_id}/customer-membership-requests",
        response_model=CustomerCommandResult,
        status_code=201,
    )
    def admin_request_create(
        account_id: UUID,
        payload: MembershipRequestCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_membership.create",
            CustomerMembershipRequest,
            None,
            None,
            lambda _: customers.create_request(db, str(account_id), payload),
            kind="customer_membership_request",
        )
        return customer_result(db, op, created=True)

    @router.post(
        "/customer-membership-requests/{membership_id}/withdraw",
        response_model=CustomerCommandResult,
    )
    def request_withdraw(
        membership_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_membership.withdraw",
            CustomerMembershipRequest,
            str(membership_id),
            if_match,
            customers.withdraw_request,
            authorize=lambda: customers.require_request(db, actor_id, str(membership_id)),
            kind="customer_membership_request",
        )
        return customer_result(db, op)

    @router.post(
        "/admin/customer-membership-requests/{membership_id}/decisions",
        response_model=CustomerCommandResult,
    )
    def request_decide(
        membership_id: UUID,
        payload: MembershipDecision,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            "customer_membership.decide",
            CustomerMembershipRequest,
            str(membership_id),
            if_match,
            lambda row: customers.decide_request(db, row, payload, actor_id),
            kind="customer_membership_request",
        )
        return customer_result(db, op)

    @router.get("/documents", response_model=Page[DocumentView])
    def worklist(
        query: Annotated[DocumentWorklistQuery, Query()], request: Request, actor_id: Actor, db: DB
    ):
        context = ctx(db, actor_id, request)
        workspaces.authorize(context, query)
        rows = [
            d
            for d in db.scalars(documents.worklist_statement(context))
            if documents.worklist_allowed(db, context, d)
            and workspaces.document_matches(db, context, query, d)
        ]
        result = page(
            db,
            rows,
            query,
            context,
            "document_worklist",
            lambda d: documents.view(db, settings, context, d),
        )
        read_event(db, context, "document.worklist_read", "/api/v1/documents")
        return result

    @router.get("/documents/{document_id}", response_model=DocumentView)
    def document(document_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB):
        context = ctx(db, actor_id, request)
        doc = documents.require_document(db, settings, context, str(document_id))
        result = documents.view(db, settings, context, doc)
        read_event(db, context, "document.metadata_read", "/api/v1/documents/{document_id}", doc.id)
        response.headers["ETag"] = etag(doc.revision)
        return result

    @router.get("/documents/{document_id}/versions", response_model=Page[VersionView])
    def history(
        document_id: UUID,
        query: Annotated[DocumentQuery, Query()],
        request: Request,
        actor_id: Actor,
        db: DB,
    ):
        context = ctx(db, actor_id, request)
        doc = documents.require_document(db, settings, context, str(document_id))
        if not documents.worklist_allowed(db, context, doc):
            raise ApiError(
                403, "ACTION_FORBIDDEN", "Full history requires current trace qualification."
            )
        rows = documents.versions(db, settings, context, doc)
        result = page(db, rows, query, context, f"versions:{doc.id}", lambda r: r)
        read_event(
            db,
            context,
            "document.versions_read",
            "/api/v1/documents/{document_id}/versions",
            doc.id,
        )
        return result

    @router.get("/public/documents/{document_id}", response_model=PublicDocumentView)
    def public_document(document_id: UUID, context: Public, db: DB):
        doc = service.resource(db, Document, str(document_id))
        if not documents.can_current(db, settings, context, doc):
            documents.unavailable()
        version = db.get(DocumentVersion, doc.current_version_id)
        read_event(
            db,
            context,
            "document.public_metadata_read",
            "/api/v1/public/documents/{document_id}",
            doc.id,
        )
        return PublicDocumentView(
            id=doc.id,
            title=version.display_title,
            current_version_id=version.id,
            media_type=version.media_type,
        )

    def document_command(
        db, request, actor_id, key, payload, action, document_id, if_match, mutate
    ):
        context = ctx(db, actor_id, request)
        op = command(
            db,
            request,
            actor_id,
            key,
            payload,
            f"document.{action}",
            Document,
            document_id,
            if_match,
            mutate,
            authorize=lambda: documents.require_document(
                db, settings, current_context(db, actor_id, context.request_id), document_id, action
            ),
            kind="document",
        )
        current = current_context(db, actor_id, context.request_id)
        doc = documents.require_document(db, settings, current, document_id)
        result = DocumentCommandResult(
            **operation_view(op).model_dump(), resource=documents.view(db, settings, current, doc)
        )
        assert_context(db, current)
        return JSONResponse(
            content=result.model_dump(mode="json"), headers={"ETag": etag(doc.revision)}
        )

    @router.post(
        "/documents/{document_id}/maintenance-assignments", response_model=DocumentCommandResult
    )
    def maintenance(
        document_id: UUID,
        payload: MaintenanceAssignment,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return document_command(
            db,
            request,
            actor_id,
            key,
            payload,
            "assign",
            str(document_id),
            if_match,
            lambda row: documents.assign(db, row, payload),
        )

    @router.get(
        "/documents/{document_id}/maintenance-candidates", response_model=Page[MaintainerOption]
    )
    def maintenance_candidates(
        document_id: UUID,
        query: Annotated[DocumentQuery, Query()],
        request: Request,
        actor_id: Actor,
        db: DB,
    ):
        context = ctx(db, actor_id, request)
        documents.require_document(db, settings, context, str(document_id), "assign")
        rows = list(
            db.scalars(select(User).where(User.account_kind == "employee", User.status == "active"))
        )
        return page(
            db,
            rows,
            query,
            context,
            f"maintainers:{document_id}",
            lambda row: MaintainerOption(
                id=row.id, username=row.username, display_name=row.display_name
            ),
        )

    @router.patch(
        "/documents/{document_id}/processing-policy", response_model=DocumentCommandResult
    )
    def policy(
        document_id: UUID,
        payload: ProcessingPolicyPatch,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return document_command(
            db,
            request,
            actor_id,
            key,
            payload,
            "policy",
            str(document_id),
            if_match,
            lambda row: documents.set_policy(db, row, payload, actor_id),
        )

    @router.post("/documents/{document_id}/redacted-links", response_model=DocumentCommandResult)
    def redacted(
        document_id: UUID,
        payload: RedactedLinkCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return document_command(
            db,
            request,
            actor_id,
            key,
            payload,
            "redact",
            str(document_id),
            if_match,
            lambda row: documents.add_link(
                db,
                settings,
                current_context(db, actor_id, str(request.state.request_id)),
                row,
                payload,
            ),
        )

    @router.get("/documents/{document_id}/review-notices", response_model=Page[ReviewNoticeView])
    def notices(
        document_id: UUID,
        query: Annotated[DocumentQuery, Query()],
        request: Request,
        actor_id: Actor,
        db: DB,
    ):
        context = ctx(db, actor_id, request)
        documents.require_document(db, settings, context, str(document_id), "notices")
        rows = list(
            db.scalars(
                select(ReviewNotice)
                .join(RedactedDocumentLink)
                .where(RedactedDocumentLink.redacted_document_id == str(document_id))
            )
        )

        def present(row):
            link = db.get(RedactedDocumentLink, row.link_id)
            source = db.get(Document, link.source_document_id, populate_existing=True)
            visible = source and documents.can_current(db, settings, context, source)
            return ReviewNoticeView(
                id=row.id,
                source_document_id=source.id if visible else None,
                basis_version_id=link.basis_version_id if visible else None,
                created_at=row.created_at,
            )

        return page(db, rows, query, context, f"notices:{document_id}", present)
