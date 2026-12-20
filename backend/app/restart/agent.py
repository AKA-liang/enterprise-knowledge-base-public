"""One current-authority tool surface for HTTP and MCP, without an agent owner identity."""

import base64
import binascii
import hashlib
from datetime import UTC, timedelta
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import delete, select

from app.core.errors import ApiError
from app.restart import business, content, documents, intake, knowledge, web
from app.restart.agent_cache import AgentFileStore, reconcile, task_available, version_for
from app.restart.agent_models import AgentCache, AgentDownload, AgentQuota, AgentTask, AgentUpload
from app.restart.agent_schemas import (
    AgentCacheReceipt,
    AgentFile,
    AgentRecords,
    AgentSearch,
    AgentTaskCreate,
    AgentTaskRef,
    AgentTaskView,
    AgentUploadComplete,
    AgentUploadPart,
    AgentUploadStart,
    AgentWeb,
)
from app.restart.audit import aware
from app.restart.commands import begin_command, etag, record_result
from app.restart.context import current_context, refresh_context
from app.restart.control import verify_current
from app.restart.database import lock_installation
from app.restart.file_schemas import DigestBody, PartFingerprint
from app.restart.file_store import checksum
from app.restart.models import AuditEvent, ProcessingPolicy, VersionCandidate, now
from app.restart.source_models import BusinessProcessingPolicy

PROTOCOL = "2025-11-25"
TOOLS = {
    "start_task": (AgentTaskCreate, True, False, "开始当前用户的任务；联网仅按用户明确选择开启。"),
    "finish_task": (AgentTaskRef, True, False, "结束任务并立即禁用和清理任务副本。"),
    "search_documents": (AgentSearch, False, False, "按当前权限搜索资料；只返回有据片段及版本。"),
    "query_records": (AgentRecords, False, False, "读取已授权对象的原始业务值，不做统计计算。"),
    "read_file": (AgentFile, True, False, "取得账号、任务和版本绑定的短时原件入口。"),
    "start_upload": (AgentUploadStart, True, True, "代表当前员工开始上传；不得替换使用者身份。"),
    "upload_part": (AgentUploadPart, True, True, "上传当前任务的原件分片，校验字节和摘要。"),
    "complete_upload": (AgentUploadComplete, True, True, "提交完整上传进入统一扫描和审核流程。"),
    "web_search": (AgentWeb, True, True, "仅用于员工明确开启的联网任务；输入用户原问题或关键词。"),
}


def tool_list(ctx):
    result = []
    for name, (model, mutation, employee_only, description) in TOOLS.items():
        if employee_only and ctx.kind != "employee":
            continue
        schema = model.model_json_schema()
        if mutation:
            schema["properties"]["request_key"] = {
                "type": "string",
                "minLength": 8,
                "maxLength": 128,
            }
            schema.setdefault("required", []).append("request_key")
        result.append(
            {
                "name": name,
                "description": description,
                "inputSchema": schema,
                "annotations": {
                    "readOnlyHint": not mutation,
                    "destructiveHint": False,
                    "idempotentHint": mutation,
                    "openWorldHint": name == "web_search",
                },
            }
        )
    return result


def charge(factory, settings, actor_id):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        current_context(db, actor_id, "00000000-0000-0000-0000-000000000000")
        reconcile(db, settings)
        bucket = int(now().timestamp()) // 60
        row = db.get(AgentQuota, (actor_id, bucket))
        if row and row.requests >= settings.agent_calls_per_minute:
            raise ApiError(429, "AGENT_RATE_LIMIT", "The account's agent call limit was reached.")
        if not row:
            row = AgentQuota(owner_id=actor_id, bucket=bucket, requests=0)
            db.add(row)
        row.requests += 1
        db.execute(delete(AgentQuota).where(AgentQuota.bucket < bucket - 2))


def owned_task(db, ctx, identity, *, active=True):
    row = db.get(AgentTask, str(identity), populate_existing=True)
    if row is None or row.owner_id != ctx.user_id:
        documents.unavailable()
    if active and not task_available(row):
        raise ApiError(409, "AGENT_TASK_CLOSED", "The task has ended or expired.")
    return row


def task_view(db, row):
    caches = list(db.scalars(select(AgentCache).where(AgentCache.task_id == row.id)))
    return AgentTaskView(
        id=row.id,
        caller_ref=row.caller_ref,
        status=row.state,
        web_enabled=row.web_enabled,
        created_at=row.created_at,
        expires_at=row.expires_at,
        ended_at=row.ended_at,
        cleanup_complete=all(c.state == "cleaned" for c in caches),
        caches=[
            AgentCacheReceipt(
                id=c.id,
                status=c.state,
                cleanup_reason=c.cleanup_reason,
                safe_error=c.safe_error,
                cleanup_attempts=c.cleanup_attempts,
                cleaned_at=aware(c.cleaned_at) if c.cleaned_at else None,
            )
            for c in caches
        ],
    )


def audit(db, ctx, name, target=None, *, error=None):
    db.add(
        AuditEvent(
            actor_kind=ctx.kind,
            actor_user_id=ctx.user_id,
            caller_ref=db.info.get("agent_caller_ref"),
            action="agent." + name,
            resource_ref="/api/v1/agent/calls",
            target_id=target,
            request_id=ctx.request_id,
            result="denied" if error else "read",
            safe_error=error,
        )
    )


def command(db, settings, ctx, call, authorize):
    return begin_command(
        db,
        settings,
        actor_id=ctx.user_id,
        method="POST",
        resource="/api/v1/agent/calls",
        key=call.request_key,
        payload=call,
        action="agent." + call.name,
        request_id=ctx.request_id,
        authorize=authorize,
    )


def applied(db, op, target, phase):
    op.target_id, op.state, op.phase = target, "applied", phase
    record_result(db, op, aggregate_kind="agent_task", revision=op.revision, result="applied")
    db.commit()


def read_file(db, settings, ctx, call, args):
    task = owned_task(db, ctx, args.task_id)
    probe = SimpleNamespace(document_id=str(args.document_id), version_id=str(args.version_id))
    version = version_for(db, settings, task, probe)
    op, replay = command(db, settings, ctx, call, lambda: version_for(db, settings, task, probe))
    if replay:
        grant = db.get(AgentDownload, op.target_id)
        if grant is None:
            raise ApiError(409, "AGENT_RESULT_UNCONFIRMED", "Original read outcome is unconfirmed.")
        return download_view(db, settings, ctx, grant)
    data = content.read_verified(db, settings, version)
    cache = db.scalar(
        select(AgentCache).where(
            AgentCache.task_id == task.id,
            AgentCache.version_id == version.id,
            AgentCache.state == "active",
        )
    )
    if cache is None:
        cache = AgentCache(
            task_id=task.id,
            document_id=version.document_id,
            version_id=version.id,
            sha256=checksum(data),
            size=len(data),
            retry_after=now() + timedelta(seconds=60),
        )
        db.add(cache)
        db.flush()
        cache.storage_ref = f"files/{cache.id}.bin"
        op.target_id, op.phase = cache.id, "writing"
        # A durable cache inventory precedes bytes, including interrupted writes.
        db.commit()
        lock_installation(db)
        verify_current(db, settings)
        task = owned_task(db, refresh_context(db, ctx), task.id)
        db.refresh(cache)
        if cache.state != "writing" or not cache.storage_ref:
            raise ApiError(
                409, "AGENT_RESULT_UNCONFIRMED", "The task copy was already invalidated."
            )
        version_for(db, settings, task, cache)
        AgentFileStore(settings).write(cache.storage_ref, data)
        cache.state, cache.retry_after = "active", None
    else:
        cached = AgentFileStore(settings).read(cache.storage_ref)
        if checksum(cached) != checksum(data) or len(cached) != len(data):
            raise ApiError(
                503, "AGENT_CACHE_UNVERIFIED", "The task copy differs from its original."
            )
    grant = AgentDownload(
        cache_id=cache.id,
        expires_at=min(
            aware(task.expires_at), now() + timedelta(seconds=settings.agent_download_ttl_seconds)
        ),
    )
    db.add(grant)
    db.flush()
    applied(db, op, grant.id, "issued")
    return download_view(db, settings, refresh_context(db, ctx), grant)


def download_view(db, settings, ctx, grant):
    if aware(grant.expires_at) <= now():
        raise ApiError(409, "AGENT_LINK_EXPIRED", "Read the original again for a fresh short link.")
    cache = db.get(AgentCache, grant.cache_id, populate_existing=True)
    task = owned_task(db, ctx, cache.task_id)
    if cache.state != "active":
        documents.unavailable()
    version = version_for(db, settings, task, cache)
    return {
        "content_url": f"/api/v1/agent/files/{grant.id}",
        "expires_at": aware(grant.expires_at).astimezone(UTC).isoformat(),
        "filename": version.original_filename,
        "media_type": version.media_type,
        "size": cache.size,
        "sha256": cache.sha256,
        "document_id": cache.document_id,
        "version_id": cache.version_id,
    }


def download(db, settings, ctx, identity):
    grant = db.get(AgentDownload, identity)
    if grant is None:
        documents.unavailable()
    download_view(db, settings, ctx, grant)
    cache = db.get(AgentCache, grant.cache_id)
    version = version_for(db, settings, db.get(AgentTask, cache.task_id), cache)
    data = AgentFileStore(settings).read(cache.storage_ref)
    if len(data) != cache.size or checksum(data) != cache.sha256:
        raise ApiError(503, "AGENT_CACHE_UNVERIFIED", "Task-copy verification failed.")
    return data, version


def invoke(db, settings, ctx, call):
    entry = TOOLS.get(call.name)
    if not entry:
        raise ApiError(400, "AGENT_TOOL_UNKNOWN", "Unknown tool.")
    model, mutation, employee_only, _ = entry
    if mutation and not call.request_key:
        raise ApiError(400, "VALIDATION_ERROR", "A stable request key is required.")
    if employee_only and ctx.kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "This tool requires the current employee.")
    try:
        args = model.model_validate(call.arguments)
    except ValidationError as exc:
        raise ApiError(400, "VALIDATION_ERROR", "Invalid tool arguments.") from exc
    lock_installation(db)
    verify_current(db, settings)
    ctx = refresh_context(db, ctx)
    task = (
        owned_task(db, ctx, args.task_id)
        if hasattr(args, "task_id") and call.name != "finish_task"
        else None
    )
    child_key = (
        f"agent-{task.id}-" + hashlib.sha256(call.request_key.encode()).hexdigest()[:32]
        if task and call.request_key
        else call.request_key
    )
    if call.name == "start_task":
        if args.web_enabled and ctx.kind != "employee":
            raise ApiError(403, "WEB_SEARCH_FORBIDDEN", "Customer tasks cannot enable web access.")
        op, replay = command(db, settings, ctx, call, lambda: refresh_context(db, ctx))
        if replay:
            return task_view(db, owned_task(db, ctx, op.target_id, active=False)).model_dump(
                mode="json"
            )
        active = [
            t
            for t in db.scalars(select(AgentTask).where(AgentTask.owner_id == ctx.user_id))
            if task_available(t)
        ]
        if len(active) >= settings.agent_active_tasks:
            raise ApiError(
                429, "AGENT_TASK_LIMIT", "Finish an existing task before starting another."
            )
        task = AgentTask(
            owner_id=ctx.user_id,
            caller_ref=db.info["agent_caller_ref"],
            web_enabled=args.web_enabled,
            expires_at=now() + timedelta(seconds=settings.agent_task_ttl_seconds),
        )
        db.add(task)
        db.flush()
        applied(db, op, task.id, "active")
        return task_view(db, task).model_dump(mode="json")
    if call.name == "finish_task":
        task = owned_task(db, ctx, args.task_id, active=False)
        op, replay = command(
            db, settings, ctx, call, lambda: owned_task(db, ctx, task.id, active=False)
        )
        if not replay:
            if task.state == "active":
                task.state, task.ended_at = "ended", now()
            reconcile(db, settings, force=True)
            applied(db, op, task.id, "ended")
        return task_view(db, task).model_dump(mode="json")
    if call.name == "search_documents":
        result = knowledge.search(db, settings, ctx, args.search)
        for hit in result.items:
            policy = db.get(ProcessingPolicy, str(hit.document_id), populate_existing=True)
            if (
                policy is None
                or policy.external_processing_forbidden
                and not settings.agent_restricted_service
            ):
                raise ApiError(403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible agent service.")
    elif call.name == "query_records":
        result = business.query(db, settings, ctx, args.query)
        for record in result.items:
            policy = db.get(
                BusinessProcessingPolicy, str(record.object_ref), populate_existing=True
            )
            if (
                policy is None
                or policy.external_processing_forbidden
                and not settings.agent_restricted_service
            ):
                raise ApiError(403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible agent service.")
    elif call.name == "read_file":
        return read_file(db, settings, ctx, call, args)
    elif call.name == "web_search":
        if not task.web_enabled:
            raise ApiError(
                403, "WEB_SEARCH_FORBIDDEN", "The user has not enabled web for this task."
            )
        row = web.search(db, settings, ctx.user_id, ctx.request_id, args.search, child_key)
        result = web.search_view(db, ctx.user_id, row)
    elif call.name == "start_upload":
        op = intake.start(
            db,
            settings,
            ctx.user_id,
            ctx.request_id,
            args.upload,
            child_key,
            etag(args.document_revision) if args.document_revision else None,
        )
        candidate = db.get(VersionCandidate, op.target_id)
        upload = intake.attempt(db, candidate.id)
        owned_task(db, refresh_context(db, ctx), task.id)
        if db.get(AgentUpload, (task.id, upload.id)) is None:
            db.add(AgentUpload(task_id=task.id, upload_id=upload.id))
        db.commit()
        return {
            "upload": intake.upload_view(db, upload).model_dump(mode="json"),
            "candidate": intake.candidate_view(db, candidate).model_dump(mode="json"),
        }
    else:
        if db.get(AgentUpload, (task.id, str(args.upload_id))) is None:
            documents.unavailable()
        if call.name == "upload_part":
            try:
                data = base64.b64decode(args.data_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ApiError(400, "VALIDATION_ERROR", "Invalid upload encoding.") from exc
            if len(data) > settings.upload_part_bytes:
                raise ApiError(413, "UPLOAD_SIZE_LIMIT", "The upload part exceeds its limit.")
            op = intake.put_part(
                db,
                settings,
                ctx.user_id,
                ctx.request_id,
                str(args.upload_id),
                args.number,
                PartFingerprint(sha256=args.sha256, size=len(data)),
                data,
                child_key,
            )
        else:
            op = intake.change(
                db,
                settings,
                ctx.user_id,
                ctx.request_id,
                str(args.upload_id),
                DigestBody(sha256=args.sha256),
                child_key,
                etag(args.candidate_revision),
                "complete",
            )
        result = intake.candidate_view(db, db.get(VersionCandidate, op.target_id))
    audit(db, refresh_context(db, ctx), call.name, task.id if task else None)
    db.commit()
    return result.model_dump(mode="json")
