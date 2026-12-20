"""Authenticated stateless MCP Streamable HTTP plus the same typed HTTP tools."""

import json
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import ApiError, ErrorEnvelope, api_error_handler
from app.restart import agent, content
from app.restart.agent_cache import reconcile
from app.restart.agent_models import AgentTask
from app.restart.agent_schemas import (
    AgentConnection,
    AgentInvocation,
    AgentResult,
    AgentTaskView,
    RpcRequest,
    RpcResponse,
)
from app.restart.commands import decode_cursor, encode_cursor
from app.restart.context import current_context, refresh_context
from app.restart.customer_schemas import EmptyCommand
from app.restart.database import lock_installation
from app.restart.models import User
from app.restart.schemas import Page
from app.restart.security import verify_token_claims

SUPPORTED = {"2025-03-26", "2025-06-18", agent.PROTOCOL}


def metadata(settings):
    base = settings.agent_public_base_url.rstrip("/")
    parsed = urlsplit(base)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or (
            parsed.scheme != "https"
            and not (
                settings.environment in {"test", "local"}
                and parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            )
        )
    ):
        raise ApiError(503, "AGENT_NOT_CONFIGURED", "A canonical agent URL is required.")
    return {
        "resource": base + "/api/v1/agent/mcp",
        "authorization_servers": [settings.oidc_issuer],
        "bearer_methods_supported": ["header"],
        "resource_name": "Enterprise Knowledge Base",
    }


def install_agent_routes(app, router, settings, factory, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]

    def context(request, db, actor_id):
        return current_context(db, actor_id, str(request.state.request_id))

    def proxy(request, db, actor_id, transport):
        ctx = context(request, db, actor_id)
        if settings.auth_mode == "oidc":
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            claims = verify_token_claims(token, settings)
            if claims["sub"] != db.get(User, actor_id).idp_subject:
                raise ApiError(401, "AUTHENTICATION_REQUIRED", "Token subject does not match.")
            client = claims.get("azp") or claims.get("client_id")
            if (
                claims.get("azp")
                and claims.get("client_id")
                and claims["azp"] != claims["client_id"]
            ):
                raise ApiError(403, "AGENT_CLIENT_FORBIDDEN", "Conflicting signed client identity.")
        else:
            client = request.headers.get("X-Agent-Client", "rag-restart-agent")
        if (
            not isinstance(client, str)
            or client not in settings.agent_client_ids
            or len(client) > 180
        ):
            raise ApiError(
                403, "AGENT_CLIENT_FORBIDDEN", "A registered own-agent client is required."
            )
        db.info["agent_caller_ref"] = client + ":" + transport
        request.state.agent_caller_ref = db.info["agent_caller_ref"]
        return ctx

    def origin(request):
        value = request.headers.get("Origin")
        if value is not None and value not in settings.cors_origins:
            raise ApiError(403, "MCP_ORIGIN_FORBIDDEN", "This origin is not allowed.")

    @app.get(
        "/.well-known/oauth-protected-resource/api/v1/agent/mcp",
        response_model=dict,
        responses={503: {"model": ErrorEnvelope}},
    )
    def resource_metadata():
        return metadata(settings)

    @router.get("/agent/connection", response_model=AgentConnection)
    def connection(request: Request, actor_id: Actor, db: DB):
        ctx = context(request, db, actor_id)
        return AgentConnection(
            protocol_version=agent.PROTOCOL,
            http_endpoint="/api/v1/agent/calls",
            mcp_endpoint="/api/v1/agent/mcp",
            authentication=settings.auth_mode,
            task_ttl_seconds=settings.agent_task_ttl_seconds,
            download_ttl_seconds=settings.agent_download_ttl_seconds,
            calls_per_minute=settings.agent_calls_per_minute,
            active_tasks=settings.agent_active_tasks,
            tools=agent.tool_list(ctx),
        )

    @router.get("/agent/tasks", response_model=Page[AgentTaskView])
    def tasks(
        request: Request,
        actor_id: Actor,
        db: DB,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ):
        lock_installation(db)
        ctx = context(request, db, actor_id)
        reconcile(db, settings)
        basis = {
            "actor": actor_id,
            "revision": ctx.revision,
            "collection": "agent.tasks",
            "limit": limit,
        }
        after = decode_cursor(settings, cursor, basis) if cursor else None
        query = select(AgentTask).where(AgentTask.owner_id == actor_id)
        if after:
            query = query.where(AgentTask.id > after)
        rows = list(db.scalars(query.order_by(AgentTask.id).limit(limit + 1)))
        more, rows = len(rows) > limit, rows[:limit]
        result = {
            "items": [agent.task_view(db, r) for r in rows],
            "has_more": more,
            "next_cursor": encode_cursor(settings, {**basis, "last_id": rows[-1].id})
            if more
            else None,
        }
        agent.audit(db, ctx, "tasks_read")
        db.commit()
        return result

    @router.get("/agent/tasks/{task_id}", response_model=AgentTaskView)
    def task(task_id: UUID, request: Request, actor_id: Actor, db: DB):
        ctx = context(request, db, actor_id)
        lock_installation(db)
        reconcile(db, settings)
        row = agent.owned_task(db, ctx, task_id, active=False)
        result = agent.task_view(db, row)
        agent.audit(db, ctx, "task_read", row.id)
        db.commit()
        return result

    @router.post("/agent/tasks/{task_id}/end", response_model=AgentTaskView)
    def end(
        task_id: UUID,
        payload: EmptyCommand,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        ctx = context(request, db, actor_id)
        db.info["agent_caller_ref"] = "user-workbench:http"
        result = agent.invoke(
            db,
            settings,
            ctx,
            AgentInvocation(
                name="finish_task", arguments={"task_id": str(task_id)}, request_key=key
            ),
        )
        return result

    @router.post("/agent/calls", response_model=AgentResult)
    def call(payload: AgentInvocation, request: Request, actor_id: Actor, db: DB):
        ctx = proxy(request, db, actor_id, "http")
        agent.charge(factory, settings, actor_id)
        return AgentResult(name=payload.name, result=agent.invoke(db, settings, ctx, payload))

    @router.get(
        "/agent/files/{grant_id}",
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
        response_class=Response,
    )
    def file(grant_id: UUID, request: Request, actor_id: Actor, db: DB):
        ctx = proxy(request, db, actor_id, "http")
        agent.charge(factory, settings, actor_id)
        lock_installation(db)
        data, version = agent.download(db, settings, ctx, str(grant_id))
        body, status, headers = content.response_parts(data, version, request.headers.get("Range"))
        agent.audit(db, refresh_context(db, ctx), "file_download", version.id)
        db.commit()
        return Response(
            body, status_code=status, headers=headers, media_type="application/octet-stream"
        )

    @router.get(
        "/agent/mcp",
        status_code=405,
        response_model=ErrorEnvelope,
        openapi_extra={"x-mcp-optional-listen": True},
    )
    def listen(request: Request, actor_id: Actor, db: DB):
        proxy(request, db, actor_id, "mcp")
        origin(request)
        error = ApiError(405, "MCP_LISTEN_UNSUPPORTED", "Use POST for this stateless MCP endpoint.")
        response = api_error_handler(request, error)
        response.headers["Allow"] = "POST"
        agent.audit(db, context(request, db, actor_id), "listen_denied", error=error.code)
        db.commit()
        return response

    @router.post(
        "/agent/mcp",
        response_model=RpcResponse,
        response_model_exclude_none=True,
        responses={
            202: {"description": "Accepted MCP notification, no body."},
            400: {"model": ErrorEnvelope | RpcResponse},
        },
    )
    def mcp(payload: RpcRequest, request: Request, actor_id: Actor, db: DB):
        ctx = proxy(request, db, actor_id, "mcp")
        origin(request)
        if request.headers.get("MCP-Protocol-Version", "2025-03-26") not in SUPPORTED:
            raise ApiError(400, "MCP_VERSION_UNSUPPORTED", "Unsupported MCP protocol version.")
        accept = request.headers.get("Accept", "")
        if not all(t in accept for t in ("application/json", "text/event-stream")):
            raise ApiError(406, "MCP_ACCEPT_REQUIRED", "Accept JSON and event streams.")
        if payload.id is None:
            if payload.method not in {"notifications/initialized", "notifications/cancelled"}:
                raise ApiError(400, "MCP_REQUEST_INVALID", "Only supported notifications omit IDs.")
            return Response(status_code=202)
        if payload.method == "initialize":
            if not isinstance(payload.params.get("protocolVersion"), str) or not isinstance(
                payload.params.get("clientInfo"), dict
            ):
                return RpcResponse(
                    id=payload.id,
                    error={"code": -32602, "message": "Invalid initialize parameters."},
                )
            version = payload.params["protocolVersion"]
            result = {
                "protocolVersion": version if version in SUPPORTED else agent.PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "enterprise-knowledge-base", "version": "0.1.0"},
                "instructions": (
                    "按实际用户权限使用有据资料。联网须由用户主动开启；任务结束必须 finish_task。"
                ),
            }
        elif payload.method == "ping":
            result = {}
        elif payload.method == "tools/list":
            result = {"tools": agent.tool_list(ctx)}
        elif payload.method == "tools/call":
            agent.charge(factory, settings, actor_id)
            try:
                params = payload.params
                if set(params) - {"name", "arguments", "_meta"}:
                    raise ApiError(400, "VALIDATION_ERROR", "Unknown tool call fields.")
                arguments = dict(params.get("arguments", {}))
                call = AgentInvocation(
                    name=params["name"],
                    arguments=arguments,
                    request_key=arguments.pop("request_key", None),
                )
                value = agent.invoke(db, settings, ctx, call)
                result = {
                    "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                    "structuredContent": value,
                    "isError": False,
                }
            except (KeyError, TypeError, ValueError, ValidationError):
                db.rollback()
                return RpcResponse(
                    id=payload.id, error={"code": -32602, "message": "Invalid tool arguments."}
                )
            except ApiError as exc:
                db.rollback()
                agent.audit(db, ctx, "tool_denied", error=exc.code)
                db.commit()
                safe = {"error": {"code": exc.code, "message": exc.message}}
                result = {
                    "content": [{"type": "text", "text": json.dumps(safe, ensure_ascii=False)}],
                    "structuredContent": safe,
                    "isError": True,
                }
        else:
            return RpcResponse(
                id=payload.id, error={"code": -32601, "message": "Method not found."}
            )
        return RpcResponse(id=payload.id, result=result)
