"""Current-authority projections. Authorize and redact before filtering/counting/paging."""

import base64
import json
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.audit_facts import legacy_references
from app.restart.audit_schemas import LogPage, LogView, SecurityEventView, SecurityPage
from app.restart.commands import decode_cursor, digest, encode_cursor
from app.restart.context import assert_context, current_context
from app.restart.database import lock_installation
from app.restart.models import AuditEvent, Document, SecurityEvent, SecurityLogViewGrant, now


def require_system(context):
    if not context.has_role("system_admin"):
        raise ApiError(403, "ACTION_FORBIDDEN", "Current system administration is required.")


def security_allowed(db, context):
    grant = (
        db.get(SecurityLogViewGrant, context.user_id, populate_existing=True)
        if context.user_id
        else None
    )
    return bool(
        context.has_role("system_admin")
        and grant
        and grant.valid_from
        and aware(grant.valid_from) <= now()
        and grant.revoked_at is None
    )


def require_security(db, context):
    require_system(context)
    if not security_allowed(db, context):
        raise ApiError(
            403, "SECURITY_LOG_VIEW_REQUIRED", "An explicit security log view grant is required."
        )


def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def trace_allowed(db, ctx, doc):
    if doc.origin_kind in {"oa", "project", "website"}:
        return doc.lifecycle in {"available", "unlisted"} and documents.responsible_admin(
            db, ctx, doc
        )
    return bool(
        ctx.kind == "employee"
        and doc.lifecycle in {"available", "unlisted"}
        and (
            ctx.user_id in {doc.original_uploader_id, doc.maintainer_id}
            or documents.responsible_admin(db, ctx, doc)
        )
    )


def own_departments(ctx):
    return {s for r, s in ctx.roles if r == "department_knowledge_admin"}


def permitted_scope(ctx, item, all_scopes=False):
    return all_scopes or (
        item.get("kind") == "department" and item.get("id") in own_departments(ctx)
    )


def typed_scopes(values):
    return [
        {"kind": v["kind"], "id": v.get("id")}
        for v in values
        if v.get("kind") in {"company", "public", "department", "customer_unit", "customer_account"}
    ]


def safe_changes(changes, ctx, all_scopes):
    result = {}
    if changes.get("approval_action") in {
        "open_scope",
        "activate_version",
        "restore_version_safety",
        "revoke_scope",
        "unlist",
        "restore",
    }:
        result["approval_action"] = changes["approval_action"]
    for key in ("before_scopes", "after_scopes"):
        if key in changes:
            result[key] = [
                s for s in typed_scopes(changes[key]) if permitted_scope(ctx, s, all_scopes)
            ]
    return result


def project_document(db, ctx, event, fact, *, governance=False):
    doc = db.get(Document, fact["document_id"], populate_existing=True)
    if not doc or doc.lifecycle not in {"available", "unlisted"}:
        return None
    if governance:
        scopes = typed_scopes(fact.get("scopes", []))
        company = ctx.has_role("company_knowledge_admin") and (
            documents.governs(db, ctx, doc)
            or any(
                s["kind"] in {"company", "public", "customer_unit", "customer_account"}
                for s in scopes
            )
            or len({s["id"] for s in scopes if s["kind"] == "department"}) > 1
        )
        department = any(permitted_scope(ctx, s) for s in scopes)
        # An unrelated employee's never-shared private document is excluded first.
        if (doc.first_shared_at is None and doc.personal_owner_id) or not (company or department):
            return None
    elif not trace_allowed(db, ctx, doc):
        return None
    else:
        company = ctx.has_role("company_knowledge_admin") and documents.governs(db, ctx, doc)
    all_scopes = company or (not governance and ctx.user_id == doc.original_uploader_id)
    allowed = [
        s for s in typed_scopes(fact.get("scopes", [])) if permitted_scope(ctx, s, all_scopes)
    ]
    # A maintainer can trace the chain; foreign governance identities remain hidden.
    full = (
        all_scopes or bool(allowed) or (not fact.get("scopes") and ctx.user_id == doc.maintainer_id)
    )
    return LogView(
        event_id=event.id,
        occurred_at=event.created_at,
        action=event.action,
        result=event.result,
        document_id=doc.id,
        version_id=fact.get("version_id"),
        summary_only=not full,
        actor_id=event.actor_user_id if full else None,
        caller_ref=event.caller_ref if full else None,
        request_id=event.request_id if full else None,
        operation_id=event.operation_id if full else None,
        resource_id=event.target_id if full else None,
        safe_error=event.safe_error if full else None,
        scopes=allowed if full else [],
        details=safe_changes(fact.get("changes", {}), ctx, all_scopes) if full else {},
    )


def project_operations(event):
    if event.category in {"document", "personal_purge"} or event.action.startswith(
        ("document.", "file.", "approval.", "scope_batch.")
    ):
        return None
    details = {
        k: event.safe_details[k]
        for k in (
            "previous_status",
            "new_status",
            "days_before",
            "days_after",
            "enabled",
            "query_category",
            "returned_count",
            "start",
            "end",
            "deleted_count",
            "attempt",
            "policy_revision",
        )
        if k in event.safe_details
    }
    return LogView(
        event_id=event.id,
        occurred_at=event.created_at,
        action=event.action,
        result=event.result,
        actor_id=event.actor_user_id,
        caller_ref=event.caller_ref,
        request_id=event.request_id,
        operation_id=event.operation_id,
        resource_id=event.target_id,
        safe_error=event.safe_error,
        details=details,
    )


def query_stamp(settings, ctx, category, query, extra=None):
    base = {
        "actor": ctx.user_id,
        "revision": ctx.revision,
        "category": category,
        "query_hash": digest(settings, query.model_dump(mode="json", exclude={"cursor"})),
        "extra": extra,
    }
    snapshot = now().isoformat()
    if query.cursor:
        try:
            raw = base64.urlsafe_b64decode(query.cursor + "=" * (-len(query.cursor) % 4))
            snapshot = json.loads(raw[32:])["snapshot"]
            datetime.fromisoformat(snapshot)
        except (ValueError, TypeError, KeyError) as exc:
            raise ApiError(400, "VALIDATION_ERROR", "Invalid cursor.") from exc
    stamp = {**base, "snapshot": snapshot}
    last = decode_cursor(settings, query.cursor, stamp) if query.cursor else None
    return stamp, aware(datetime.fromisoformat(snapshot)), last


def matches(view, query):
    if query.start and aware(view.occurred_at) < query.start:
        return False
    if query.end and aware(view.occurred_at) > query.end:
        return False
    for name in ("action", "result", "actor_id", "document_id"):
        wanted = getattr(query, name)
        if wanted is not None and str(getattr(view, name, None)) != str(wanted):
            return False
    return query.department_id is None or any(
        str(s.id) == str(query.department_id) for s in getattr(view, "scopes", [])
    )


def page(settings, views, query, stamp, last):
    views.sort(key=lambda v: str(v.event_id))
    total = len(views)
    remaining = [v for v in views if last is None or str(v.event_id) > last]
    more = len(remaining) > query.limit
    items = remaining[: query.limit]
    return dict(
        items=items,
        total=total,
        has_more=more,
        next_cursor=encode_cursor(settings, {**stamp, "last_id": str(items[-1].event_id)})
        if more
        else None,
    )


def access_event(db, ctx, category, query, count):
    db.add(
        AuditEvent(
            actor_kind=ctx.kind,
            actor_user_id=ctx.user_id,
            action="audit.query",
            resource_ref="audit",
            request_id=ctx.request_id,
            category="audit_access",
            result="read",
            safe_details={
                "query_category": category,
                "returned_count": count,
                "start": query.start.isoformat() if query.start else None,
                "end": query.end.isoformat() if query.end else None,
            },
        )
    )


def logs(db, settings, actor_id, request_id, category, query, document_id=None):
    # Serialize response preparation with role/maintenance changes, including counts.
    lock_installation(db)
    ctx = current_context(db, actor_id, request_id)
    if category == "document":
        doc = db.get(Document, document_id, populate_existing=True)
        if doc is None or not trace_allowed(db, ctx, doc):
            documents.unavailable()
    elif category == "governance":
        if not (ctx.has_role("company_knowledge_admin") or own_departments(ctx)):
            raise ApiError(403, "ACTION_FORBIDDEN", "Current knowledge administration is required.")
    else:
        require_system(ctx)
    stamp, snapshot, last = query_stamp(settings, ctx, category, query, document_id)
    views = []
    for event in db.scalars(select(AuditEvent).where(AuditEvent.created_at <= snapshot)):
        if event.category == "personal_purge":
            continue
        if category == "operations":
            view = project_operations(event)
        elif category == "governance" and event.category in {"business", "sources"}:
            view = (
                LogView(
                    event_id=event.id,
                    occurred_at=event.created_at,
                    action=event.action,
                    result=event.result,
                    actor_id=event.actor_user_id,
                    request_id=event.request_id,
                    operation_id=event.operation_id,
                    resource_id=event.target_id,
                    safe_error=event.safe_error,
                    details={
                        k: event.safe_details[k]
                        for k in ("before", "after")
                        if k in event.safe_details
                    },
                )
                if ctx.has_role("company_knowledge_admin")
                and not query.department_id
                and not query.document_id
                else None
            )
        else:
            view = None
            for fact in event.subjects or legacy_references(db, event):
                if document_id and fact["document_id"] != document_id:
                    continue
                if query.document_id and fact["document_id"] != str(query.document_id):
                    continue
                projected = project_document(
                    db, ctx, event, fact, governance=category == "governance"
                )
                if projected and (
                    not query.department_id
                    or any(str(s.id) == str(query.department_id) for s in projected.scopes)
                ):
                    view = projected
                    break
        if view and matches(view, query):
            views.append(view)
    result = LogPage(**page(settings, views, query, stamp, last))
    assert_context(db, ctx)
    access_event(db, ctx, category, query, len(result.items))
    db.commit()
    return result


def security_logs(db, settings, actor_id, request_id, query):
    from app.restart.retention import cutoff_for, policy

    lock_installation(db)
    ctx = current_context(db, actor_id, request_id)
    require_security(db, ctx)
    current = policy(db)
    stamp, snapshot, last = query_stamp(settings, ctx, "security", query, current.revision)
    # Expired bytes are never returned even when a physical cleanup is retrying.
    rows = db.scalars(
        select(SecurityEvent).where(
            SecurityEvent.created_at > cutoff_for(current.days),
            SecurityEvent.created_at <= snapshot,
        )
    )
    views = []
    for row in rows:
        view = SecurityEventView(
            event_id=row.id,
            occurred_at=row.created_at,
            ip_address=row.ip_address,
            visitor_session_id=row.visitor_session_id,
            request_id=row.request_id,
            action=row.action,
            resource_ref=row.resource_ref,
            resource_id=row.resource_id,
            result=row.result,
            http_status=row.http_status,
        )
        if matches(view, query) and (not query.ip_address or row.ip_address == query.ip_address):
            views.append(view)
    result = SecurityPage(
        **page(settings, views, query, stamp, last),
        retention_days=current.days,
        policy_revision=current.revision,
    )
    access_event(db, ctx, "security", query, len(result.items))
    db.commit()
    return result
