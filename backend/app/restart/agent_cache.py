"""Physical task-copy cleanup is independent of the authorization to read an original."""

import os
from datetime import timedelta

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import content
from app.restart.agent_models import AgentCache, AgentTask
from app.restart.audit import aware
from app.restart.context import current_context
from app.restart.file_store import FileStore
from app.restart.models import AuditEvent, ProcessingPolicy, now


class AgentFileStore(FileStore):
    def __init__(self, settings):
        configured = settings.agent_cache_root or settings.data_root / "agent-cache"
        if any(p.is_symlink() or os.path.isjunction(p) for p in (configured, *configured.parents)):
            raise ApiError(503, "AGENT_CACHE_UNAVAILABLE", "Managed cache links are forbidden.")
        self.root, self.limit = settings.agent_files_root, settings.upload_max_bytes
        for other in (
            settings.object_root,
            settings.facts_root,
            settings.backups_root,
            settings.native_root,
        ):
            if self.root.is_relative_to(other) or other.is_relative_to(self.root):
                raise ApiError(503, "AGENT_CACHE_UNAVAILABLE", "Cache storage must be isolated.")


def task_available(task):
    return task is not None and task.state == "active" and aware(task.expires_at) > now()


def version_for(db, settings, task, cache):
    if not task_available(task):
        raise ApiError(409, "AGENT_TASK_CLOSED", "This task is no longer active.")
    ctx = current_context(db, task.owner_id, "00000000-0000-0000-0000-000000000000")
    version = content.require_version(
        db, settings, ctx, cache.document_id, cache.version_id, "download"
    )
    policy = db.get(ProcessingPolicy, cache.document_id, populate_existing=True)
    if policy is None or (
        policy.external_processing_forbidden and not settings.agent_restricted_service
    ):
        raise ApiError(403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible agent service.")
    return version


def clean(db, settings, task, cache, reason):
    cache.state, cache.cleanup_reason = "cleanup_pending", reason
    cache.cleanup_attempts += 1
    try:
        if cache.storage_ref:
            store = AgentFileStore(settings)
            store.remove(cache.storage_ref)
            if store.path(cache.storage_ref).exists():
                raise ApiError(503, "CLEANUP_INCOMPLETE", "Managed cache bytes remain.")
        cache.state, cache.storage_ref, cache.sha256, cache.size = "cleaned", None, None, 0
        cache.safe_error, cache.retry_after, cache.cleaned_at = None, None, now()
    except (ApiError, OSError):
        cache.state, cache.safe_error = "cleanup_failed", "AGENT_CACHE_CLEANUP_FAILED"
        cache.retry_after = now() + timedelta(seconds=30)
    db.add(
        AuditEvent(
            actor_kind="system",
            caller_ref=task.caller_ref,
            action="agent.cache_cleanup",
            resource_ref="agent_file_cache",
            target_id=cache.id,
            request_id="00000000-0000-0000-0000-000000000000",
            result="applied" if cache.state == "cleaned" else "failed",
            safe_error=cache.safe_error,
            safe_details={"attempt": cache.cleanup_attempts},
        )
    )


def reconcile(db, settings, *, force=False, close_all=False):
    inventory(db, settings)
    # Inventory may reopen a cleaned receipt when a late copy appears. Sessions
    # disable autoflush; include that row in the cleanup query below immediately.
    db.flush()
    tasks = {r.id: r for r in db.scalars(select(AgentTask))}
    for task in tasks.values():
        if task.state == "active" and (close_all or aware(task.expires_at) <= now()):
            task.state, task.ended_at = "recovery_closed" if close_all else "expired", now()
    for cache in db.scalars(select(AgentCache).where(AgentCache.state != "cleaned")):
        task = tasks[cache.task_id]
        reason = cache.cleanup_reason
        if not task_available(task):
            reason = "task_" + task.state
        elif cache.state in {"cleanup_pending", "cleanup_failed"}:
            reason = reason or "invalidated"
        elif cache.state == "writing":
            if cache.retry_after and aware(cache.retry_after) <= now():
                reason = "interrupted_write"
            else:
                continue
        else:
            try:
                version_for(db, settings, task, cache)
            except ApiError:
                reason = "current_access_changed"
        if reason:
            if (
                cache.state == "cleanup_failed"
                and cache.retry_after
                and aware(cache.retry_after) > now()
                and not force
            ):
                continue
            clean(db, settings, task, cache, reason)


def purge_document(db, settings, document_id):
    inventory(db, settings)
    db.flush()
    for cache in db.scalars(select(AgentCache).where(AgentCache.document_id == document_id)):
        if cache.state != "cleaned":
            clean(db, settings, db.get(AgentTask, cache.task_id), cache, "personal_content_cleared")
    db.flush()
    verify_document(db, settings, document_id)


def verify_document(db, settings, document_id):
    inventory(db, settings)
    for cache in db.scalars(select(AgentCache).where(AgentCache.document_id == document_id)):
        if cache.state != "cleaned" or cache.storage_ref or cache.sha256 or cache.size:
            raise ApiError(503, "AGENT_CACHE_CLEANUP_FAILED", "Personal task copies remain.")


def inventory(db, settings):
    store = AgentFileStore(settings)
    rows = {f"files/{c.id}.bin": c for c in db.scalars(select(AgentCache))}
    if not store.root.exists():
        return
    for path in store.root.rglob("*"):
        reference = path.relative_to(store.root).as_posix()
        checked = store.path(reference)
        if checked.is_file():
            cache = rows.get(reference)
            if cache is None or (cache.storage_ref and cache.storage_ref != reference):
                raise ApiError(
                    503, "AGENT_CACHE_INVENTORY_UNVERIFIED", "Unknown managed task copy."
                )
            if cache.state == "cleaned":
                # A known late copy is still associated with its original owner,
                # but can never become readable again through the old receipt.
                cache.storage_ref, cache.state = reference, "cleanup_pending"
                cache.cleanup_reason, cache.retry_after = "late_copy", None
