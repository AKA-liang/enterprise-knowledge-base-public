from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from app.core.errors import ApiError, ErrorEnvelope, api_error_handler
from app.restart import service, workspaces
from app.restart.agent_routes import install_agent_routes
from app.restart.agent_routes import metadata as agent_metadata
from app.restart.approval_routes import install_approval_routes
from app.restart.audit import security_allowed
from app.restart.audit_routes import install_audit_routes
from app.restart.business_routes import install_business_routes
from app.restart.commands import decode_cursor, encode_cursor, etag, operation_view
from app.restart.config import RestartSettings
from app.restart.context import actions, assert_context, current_context
from app.restart.control import verify_current
from app.restart.database import create_database, sessions, verify_database
from app.restart.domain_routes import install_domain_routes
from app.restart.file_routes import install_file_routes
from app.restart.file_schemas import FORMATS
from app.restart.identity import RestartIdentityProvider
from app.restart.knowledge_routes import install_knowledge_routes
from app.restart.models import AuditEvent, CustomerUnit, Department, Installation, Operation, User
from app.restart.purge_routes import install_purge_routes
from app.restart.schemas import (
    AccountCreate,
    AccountPatch,
    AccountQuery,
    AccountStatus,
    AccountView,
    ActorRefView,
    CapabilitiesView,
    CommandResult,
    DepartmentCreate,
    DepartmentPatch,
    DepartmentQuery,
    DepartmentStatus,
    DepartmentView,
    MembershipSet,
    MeView,
    OperationView,
    Page,
    RoleSet,
)
from app.restart.security import (
    account_view,
    current_user,
    is_system_admin,
    require_admin,
    verify_token,
)
from app.restart.security_events import query_category, record_security
from app.restart.web_routes import install_web_routes


def department_view(row: Department) -> DepartmentView:
    return DepartmentView(
        id=row.id, name=row.name, parent_id=row.parent_id, status=row.status, revision=row.revision
    )


def create_app(settings: RestartSettings | None = None, *, provider=None, engine=None) -> FastAPI:
    settings = settings or RestartSettings()
    engine = engine or create_database(settings)
    factory = sessions(engine)
    provider = provider or RestartIdentityProvider(settings)

    @asynccontextmanager
    async def lifespan(_):
        verify_database(engine, settings.instance_id)
        # No legacy maintenance loops, Celery schedules, or ingestion workers.
        yield

    app = FastAPI(
        title="Enterprise Knowledge Base Restart API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.environment != "production" else None,
        openapi_url="/api/openapi.json" if settings.environment != "production" else None,
    )
    app.state.sessions, app.state.provider, app.state.settings = factory, provider, settings
    app.state.token_verifier = verify_token
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "If-Match",
            "Idempotency-Key",
            "X-Request-ID",
            "X-Dev-Subject",
            "X-Content-SHA256",
            "Range",
            "MCP-Protocol-Version",
            "X-Agent-Client",
        ],
        expose_headers=[
            "ETag",
            "X-Request-ID",
            "Content-Range",
            "Content-Disposition",
            "WWW-Authenticate",
        ],
    )

    def verify_access_gate():
        from app.restart.database import lock_installation

        with factory.begin() as guard_db:
            lock_installation(guard_db)
            verify_current(guard_db, settings)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        try:
            request_id = UUID(request.headers.get("X-Request-ID", ""))
        except ValueError:
            request_id = uuid4()
        request.state.request_id = request_id
        request.state.audit_category = query_category(request.url.path)
        if request.url.path.startswith("/api/v1/"):
            try:
                await run_in_threadpool(verify_access_gate)
            except ApiError as exc:
                response = api_error_handler(request, exc)
                response.headers["X-Request-ID"] = str(request_id)
                response.headers["Cache-Control"] = "no-store"
                return response
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/"):
            try:
                # Function-scoped DB dependencies have closed before this lock.
                # A durable fact may have arrived after admission, including a
                # purge intent whose following database transaction rolled back.
                await run_in_threadpool(verify_access_gate)
            except ApiError as exc:
                response = api_error_handler(request, exc)
                response.headers["X-Request-ID"] = str(request_id)
                response.headers["Cache-Control"] = "no-store"
                return response
        try:
            record_security(factory, request, response.status_code)
        except SQLAlchemyError:
            response = api_error_handler(
                request,
                ApiError(503, "DEPENDENCY_UNAVAILABLE", "Security audit storage is unavailable."),
            )
        response.headers["X-Request-ID"] = str(request_id)
        response.headers["Cache-Control"] = "no-store"
        if response.status_code == 401 and request.url.path.startswith("/api/v1/agent/"):
            base = agent_metadata(settings)["resource"].removesuffix("/api/v1/agent/mcp")
            response.headers["WWW-Authenticate"] = (
                'Bearer resource_metadata="'
                + base
                + '/.well-known/oauth-protected-resource/api/v1/agent/mcp"'
            )
        return response

    def record_error(request: Request, code: str, status: int):
        route = request.scope.get("route")
        with factory.begin() as db:
            db.add(
                AuditEvent(
                    actor_kind=getattr(request.state, "actor_kind", "visitor"),
                    actor_user_id=getattr(request.state, "actor_id", None),
                    visitor_session_id=getattr(request.state, "visitor_session_id", None),
                    action="audit.query_denied"
                    if getattr(request.state, "audit_category", None) and request.method == "GET"
                    else "http.command_rejected"
                    if status < 500
                    else "http.command_failed",
                    resource_ref=getattr(route, "path", "unmatched_route"),
                    request_id=str(request.state.request_id),
                    result="denied" if status < 500 else "failed",
                    safe_error=code,
                    category="audit_access"
                    if getattr(request.state, "audit_category", None)
                    else "operations",
                    safe_details={
                        "query_category": request.state.audit_category,
                        "returned_count": 0,
                    }
                    if getattr(request.state, "audit_category", None)
                    else {},
                )
            )

    @app.exception_handler(ApiError)
    async def api_failure(request: Request, exc: ApiError):
        try:
            record_error(request, exc.code, exc.status_code)
        except SQLAlchemyError:
            exc = ApiError(503, "DEPENDENCY_UNAVAILABLE", "Audit storage is unavailable.")
        return api_error_handler(request, exc)

    @app.exception_handler(HTTPException)
    async def http_failure(request: Request, exc: HTTPException):
        return await api_failure(
            request,
            ApiError(
                exc.status_code,
                "RESOURCE_NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR",
                "The requested route is unavailable.",
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc):
        if request.url.path == "/api/v1/agent/mcp":
            record_error(request, "MCP_REQUEST_INVALID", 400)
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32700
                        if any(e["type"] == "json_invalid" for e in exc.errors())
                        else -32600,
                        "message": "Invalid JSON-RPC request.",
                    },
                },
            )
        return await api_failure(
            request, ApiError(400, "VALIDATION_ERROR", "Invalid request fields.")
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, _):
        return await api_failure(request, ApiError(500, "INTERNAL_ERROR", "The operation failed."))

    def get_db():
        with factory() as db:
            try:
                yield db
            except Exception:
                db.rollback()
                raise

    DB = Annotated[object, Depends(get_db, scope="function")]
    bearer = HTTPBearer(auto_error=False)

    def get_actor(
        request: Request,
        db: DB,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if request.headers.get("Authorization") is not None:
            if credentials is None:
                raise ApiError(401, "AUTHENTICATION_REQUIRED", "A valid login is required.")
            subject = app.state.token_verifier(credentials.credentials, settings)
        elif settings.auth_mode == "dev" and request.headers.get("X-Dev-Subject"):
            subject = request.headers["X-Dev-Subject"]
        else:
            raise ApiError(401, "AUTHENTICATION_REQUIRED", "A valid login is required.")
        user = db.scalar(select(User).where(User.idp_subject == subject))
        if user is None:
            raise ApiError(401, "AUTHENTICATION_REQUIRED", "A bound account is required.")
        user = current_user(db, user.id)
        request.state.actor_id, request.state.actor_kind = user.id, user.account_kind
        if settings.auth_mode == "oidc":
            external = provider.get(subject)
            if external is None or not external.enabled or external.username != user.login_key:
                raise ApiError(401, "AUTHENTICATION_REQUIRED", "Identity is not currently enabled.")
        return user.id

    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]
    Match = Annotated[str | None, Header(alias="If-Match")]
    responses = {
        code: {"model": ErrorEnvelope}
        for code in (400, 401, 403, 404, 405, 406, 409, 413, 415, 416, 428, 429, 500, 503)
    }
    router = APIRouter(prefix="/api/v1", responses=responses)

    def capabilities(db, actor_id):
        context = current_context(db, actor_id, str(uuid4()))
        return actions(context) + (
            ["security.events.read"] if security_allowed(db, context) else []
        )

    @app.get("/health/live", tags=["Health"], responses={503: {"model": ErrorEnvelope}})
    def live():
        return {"status": "live", "profile": "restart", "stage": "B-00-E"}

    @app.get("/health/ready", tags=["Health"], responses={503: {"model": ErrorEnvelope}})
    def ready():
        try:
            verify_database(engine, settings.instance_id)
            with factory() as guard_db:
                verify_current(guard_db, settings)
        except (SQLAlchemyError, RuntimeError) as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Restart database is not ready.") from exc
        return {"status": "ready", "profile": "restart", "legacy_workers_enabled": False}

    @router.get("/me", response_model=MeView)
    def me(request: Request, actor_id: Actor, db: DB):
        context = current_context(db, actor_id, str(request.state.request_id))
        user = current_user(db, actor_id)
        view = account_view(db, user, effective_only=True)
        result = MeView(
            user_id=user.id,
            username=user.username,
            account_kind=user.account_kind,
            display_name=user.display_name,
            status=user.status,
            department_ids=view.department_ids,
            role_assignments=view.role_assignments,
            access_revision=user.access_revision,
            capabilities=capabilities(db, actor_id),
            customer_unit_id=context.customer_unit_id,
            customer_unit_name=db.get(CustomerUnit, context.customer_unit_id).name
            if context.customer_unit_id
            else None,
            actor=ActorRefView(
                kind=context.kind, user_id=actor_id, request_id=request.state.request_id
            ),
            context_revision=context.revision,
            work_scopes=workspaces.options(db, context),
        )
        assert_context(db, context)
        return result

    @router.get("/capabilities", response_model=CapabilitiesView)
    def available(request: Request, actor_id: Actor, db: DB):
        context = current_context(db, actor_id, str(request.state.request_id))
        result = capabilities(db, actor_id)
        assert_context(db, context)
        return CapabilitiesView(
            actions=result,
            implemented_stage="B-00-E",
            supported_upload_formats=list(FORMATS),
            upload_max_bytes=settings.upload_max_bytes,
            upload_part_bytes=settings.upload_part_bytes,
        )

    def listing(db, model, query, actor_id):
        require_admin(db, actor_id)
        marker = db.get(Installation, 1, populate_existing=True)
        context = {
            "actor": actor_id,
            "query": query.model_dump(exclude={"cursor"}),
            "collection": model.__tablename__,
            "revision": marker.revision,
        }
        statement = select(model)
        if query.cursor:
            statement = statement.where(model.id > decode_cursor(settings, query.cursor, context))
        if query.status:
            statement = statement.where(model.status == query.status)
        if isinstance(query, AccountQuery) and query.account_kind:
            statement = statement.where(User.account_kind == query.account_kind)
        if query.search:
            field = User.username if model is User else Department.name
            statement = statement.where(field.contains(query.search, autoescape=True))
        rows = list(db.scalars(statement.order_by(model.id).limit(query.limit + 1)))
        more, rows = len(rows) > query.limit, rows[: query.limit]
        views = [account_view(db, r) if model is User else department_view(r) for r in rows]
        require_admin(db, actor_id)
        if db.get(Installation, 1, populate_existing=True).revision != context["revision"]:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "The listing context changed; reload.")
        cursor = encode_cursor(settings, {**context, "last_id": rows[-1].id}) if more else None
        return {"items": views, "next_cursor": cursor, "has_more": more}

    @router.get("/admin/accounts", response_model=Page[AccountView])
    def accounts(query: Annotated[AccountQuery, Query()], actor_id: Actor, db: DB):
        return listing(db, User, query, actor_id)

    @router.get("/admin/departments", response_model=Page[DepartmentView])
    def departments(query: Annotated[DepartmentQuery, Query()], actor_id: Actor, db: DB):
        return listing(db, Department, query, actor_id)

    @router.get("/admin/accounts/{account_id}", response_model=AccountView)
    def account(account_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB):
        require_admin(db, actor_id)
        context = current_context(db, actor_id, str(request.state.request_id))
        row = service.resource(db, User, str(account_id))
        response.headers["ETag"] = etag(row.revision)
        result = account_view(db, row)
        assert_context(db, context)
        return result

    @router.get("/admin/departments/{department_id}", response_model=DepartmentView)
    def department(
        department_id: UUID, request: Request, response: Response, actor_id: Actor, db: DB
    ):
        require_admin(db, actor_id)
        context = current_context(db, actor_id, str(request.state.request_id))
        row = service.resource(db, Department, str(department_id))
        response.headers["ETag"] = etag(row.revision)
        result = department_view(row)
        assert_context(db, context)
        return result

    def command_response(db, op, *, created=False):
        row = None
        if op.state != "failed":
            model = User if op.action.startswith("account.") else Department
            target = db.get(model, op.target_id)
            if target:
                row = account_view(db, target) if model is User else department_view(target)
        result = CommandResult(**operation_view(op).model_dump(), resource=row)
        code = (
            202
            if op.state in {"pending", "pending_reconciliation"}
            else (201 if created and op.state == "applied" else 200)
        )
        return JSONResponse(
            status_code=code,
            content=result.model_dump(mode="json"),
            headers={"ETag": etag(row.revision)} if row else {},
        )

    @router.post(
        "/admin/accounts",
        response_model=CommandResult,
        status_code=201,
        responses={200: {"model": CommandResult}, 202: {"model": CommandResult}},
    )
    def account_create(
        payload: AccountCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        op = service.create_account(
            db,
            settings,
            provider,
            actor_id=actor_id,
            key=key,
            payload=payload,
            request_id=str(request.state.request_id),
        )
        return command_response(db, op, created=True)

    @router.post(
        "/admin/accounts/{account_id}/status-events",
        response_model=CommandResult,
        responses={202: {"model": CommandResult}},
    )
    def change_status(
        account_id: UUID,
        payload: AccountStatus,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        op = service.account_status(
            db,
            settings,
            provider,
            actor_id=actor_id,
            user_id=str(account_id),
            key=key,
            if_match=if_match,
            payload=payload,
            request_id=str(request.state.request_id),
        )
        return command_response(db, op)

    def local(db, request, actor_id, key, payload, action, model, target_id, if_match, mutate):
        op = service.local_command(
            db,
            settings,
            actor_id=actor_id,
            method=request.method,
            route=request.scope["route"]
            .path.replace("{account_id}", str(target_id))
            .replace("{department_id}", str(target_id)),
            key=key,
            payload=payload,
            action=action,
            request_id=str(request.state.request_id),
            model=model,
            target_id=target_id,
            if_match=if_match,
            mutate=mutate,
        )
        return command_response(db, op, created=target_id is None)

    @router.post("/admin/departments", response_model=CommandResult, status_code=201)
    def department_create(
        payload: DepartmentCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "department.create",
            Department,
            None,
            None,
            lambda _: service.create_department(db, payload),
        )

    @router.patch("/admin/accounts/{account_id}", response_model=CommandResult)
    def account_patch(
        account_id: UUID,
        payload: AccountPatch,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "account.patch",
            User,
            str(account_id),
            if_match,
            lambda row: service.patch_account(row, payload),
        )

    @router.put("/admin/accounts/{account_id}/department-memberships", response_model=CommandResult)
    def memberships(
        account_id: UUID,
        payload: MembershipSet,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "account.memberships",
            User,
            str(account_id),
            if_match,
            lambda row: service.set_memberships(db, row, payload),
        )

    @router.put("/admin/accounts/{account_id}/role-assignments", response_model=CommandResult)
    def roles(
        account_id: UUID,
        payload: RoleSet,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "account.roles",
            User,
            str(account_id),
            if_match,
            lambda row: service.set_roles(db, row, payload),
        )

    @router.patch("/admin/departments/{department_id}", response_model=CommandResult)
    def department_patch(
        department_id: UUID,
        payload: DepartmentPatch,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "department.patch",
            Department,
            str(department_id),
            if_match,
            lambda row: service.patch_department(db, row, payload),
        )

    @router.post("/admin/departments/{department_id}/status-events", response_model=CommandResult)
    def department_state(
        department_id: UUID,
        payload: DepartmentStatus,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
        if_match: Match = None,
    ):
        return local(
            db,
            request,
            actor_id,
            key,
            payload,
            "department.status",
            Department,
            str(department_id),
            if_match,
            lambda row: service.department_status(db, row, payload),
        )

    @router.get("/operations/{operation_id}", response_model=OperationView)
    def operation(operation_id: UUID, actor_id: Actor, db: DB):
        op = service.resource(db, Operation, str(operation_id))
        if op.actor_user_id != actor_id and not is_system_admin(db, current_user(db, actor_id)):
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
        return operation_view(op)

    install_domain_routes(app, router, settings, factory, get_db, get_actor)
    install_file_routes(app, router, settings, factory, get_db, get_actor)
    install_approval_routes(router, settings, get_db, get_actor)
    install_audit_routes(router, settings, factory, get_db, get_actor)
    install_purge_routes(router, settings, factory, get_db, get_actor)
    install_knowledge_routes(router, settings, factory, get_db, get_actor)
    install_business_routes(router, settings, factory, get_db, get_actor)
    install_web_routes(router, settings, get_db, get_actor)
    install_agent_routes(app, router, settings, factory, get_db, get_actor)
    app.include_router(router)

    def openapi_schema():
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            for path, methods in schema["paths"].items():
                for operation in methods.values():
                    # Validation is handled as 400/ErrorEnvelope by invalid_request.
                    operation.get("responses", {}).pop("422", None)
                if path == "/api/v1/content/{grant_id}":
                    methods["get"]["security"] = [{"HTTPBearer": []}, {}]
                if path.startswith("/api/v1/knowledge/"):
                    for operation in methods.values():
                        operation["security"] = [{"HTTPBearer": []}, {}]
                if path.startswith(("/api/v1/public/", "/api/v1/customer-registrations")):
                    for operation in methods.values():
                        operation["security"] = []
            for inferred in ("HTTPValidationError", "ValidationError"):
                schema.get("components", {}).get("schemas", {}).pop(inferred, None)
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi_schema
    return app
