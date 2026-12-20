"""Durable batches commit each item separately and resume using the original item keys."""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart import approvals, documents
from app.restart.approval_schemas import (
    ApprovalCreate,
    ApprovalDecisionCreate,
    ScopeBatchItemView,
    ScopeBatchView,
    ScopeTarget,
)
from app.restart.commands import begin_command, etag, record_result
from app.restart.context import current_context
from app.restart.database import lock_installation
from app.restart.models import (
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    Document,
    Operation,
    OutboxEvent,
    ScopeChangeBatch,
    ScopeChangeItem,
)
from app.restart.service import resource


def require_employee(db, actor_id, request_id):
    ctx = current_context(db, actor_id, request_id)
    if ctx.kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "An employee account is required.")
    return ctx


def items(db, batch_id):
    return list(
        db.scalars(
            select(ScopeChangeItem)
            .where(ScopeChangeItem.batch_id == batch_id)
            .order_by(ScopeChangeItem.position)
        )
    )


def item_state(db, item):
    if item.approval_target_id:
        t = resource(db, ApprovalTarget, item.approval_target_id)
        if t.state in approvals.PENDING:
            return "pending"
        if t.state in {"applied", "rejected"}:
            return t.state
        return "conflict" if t.state == "stale" else "cancelled"
    return item.state


def item_allowed(db, settings, ctx, item):
    if not item.approval_request_id:
        return False
    req = resource(db, ApprovalRequest, item.approval_request_id)
    doc = resource(db, Document, req.document_id)
    t = resource(db, ApprovalTarget, item.approval_target_id)
    return approvals.can_review(db, settings, ctx, req, doc, t)


def visible_items(db, settings, ctx, batch):
    def visible(item):
        if ctx.user_id == batch.actor_id:
            return True
        if not item.approval_request_id:
            return False
        req = resource(db, ApprovalRequest, item.approval_request_id)
        doc = resource(db, Document, req.document_id)
        return approvals.manager(db, ctx, req, doc) or item_allowed(db, settings, ctx, item)

    return [i for i in items(db, batch.id) if visible(i)]


def require_batch(db, settings, ctx, batch_id):
    batch = resource(db, ScopeChangeBatch, batch_id)
    if not visible_items(db, settings, ctx, batch):
        documents.unavailable()
    return batch


def view(db, settings, ctx, batch, results=None):
    batch = require_batch(db, settings, ctx, batch.id)
    rows = visible_items(db, settings, ctx, batch)
    counts = Counter(item_state(db, i) for i in rows)
    states = set(counts)
    state = (
        "processing"
        if "queued" in states
        else "pending"
        if states <= {"pending"}
        else "completed"
        if states <= {"applied"}
        else "partial"
    )
    views = []
    for i in rows:
        req = (
            resource(db, ApprovalRequest, i.approval_request_id) if i.approval_request_id else None
        )
        t = resource(db, ApprovalTarget, i.approval_target_id) if req else None
        doc = resource(db, Document, req.document_id) if req else None
        views.append(
            ScopeBatchItemView(
                id=i.id,
                document_id=i.document_id,
                version_id=i.version_id,
                action=i.action,
                target=ScopeTarget(kind=i.target_kind, id=i.target_id),
                state=item_state(db, i),
                safe_error=i.safe_error
                or ("REVIEW_BASIS_CHANGED" if t and t.state == "stale" else None),
                approval_request_id=i.approval_request_id,
                approval_target_id=i.approval_target_id,
                expected_revision=req.revision if req else None,
                allowed_actions=["approve", "reject"]
                if req and approvals.can_review(db, settings, ctx, req, doc, t, content=True)
                else [],
            )
        )
    return ScopeBatchView(
        id=batch.id,
        state=state,
        revision=batch.revision,
        counts=dict(counts),
        items=views,
        item_results={i.id: results[i.id] for i in rows if results and i.id in results},
    )


def fail_item(db, actor_id, request_id, item_id, error):
    db.rollback()
    lock_installation(db)
    require_employee(db, actor_id, request_id)
    item = resource(db, ScopeChangeItem, item_id)
    item.state = (
        "conflict"
        if error
        in {
            "ETAG_MISMATCH",
            "REVIEW_BASIS_CHANGED",
            "APPROVAL_IN_PROGRESS",
            "SCOPE_ALREADY_ACTIVE",
            "SCOPE_NOT_GRANTED",
            "SCOPE_NOT_SUSPENDED",
            "SCOPE_REQUIRES_RESTORE",
        }
        else "failed"
    )
    item.safe_error = error
    batch = resource(db, ScopeChangeBatch, item.batch_id)
    batch.revision += 1
    db.add(
        AuditEvent(
            actor_kind="employee",
            actor_user_id=actor_id,
            action="scope_batch.item.failed",
            resource_ref="/api/v1/scope-change-batches/{batch_id}",
            target_id=item.id,
            operation_id=batch.operation_id,
            request_id=request_id,
            result=item.state,
            safe_error=error,
        )
    )
    db.add(
        OutboxEvent(
            aggregate_kind="scope_change_batch",
            aggregate_id=batch.id,
            aggregate_revision=batch.revision,
            event_type="scope_batch.item.failed",
            operation_id=batch.operation_id,
            payload={"item_id": item.id, "result": item.state, "safe_error": error},
        )
    )
    db.commit()


def create(db, settings, ctx, payload, key):
    op, replay = begin_command(
        db,
        settings,
        actor_id=ctx.user_id,
        method="POST",
        resource="/api/v1/scope-change-batches",
        key=key,
        payload=payload,
        action="scope_batch.submit",
        request_id=ctx.request_id,
        authorize=lambda: require_employee(db, ctx.user_id, ctx.request_id),
    )
    if not replay:
        batch = ScopeChangeBatch(actor_id=ctx.user_id, operation_id=op.id)
        db.add(batch)
        db.flush()
        for position, entry in enumerate(payload.items):
            db.add(
                ScopeChangeItem(
                    batch_id=batch.id,
                    position=position,
                    document_id=str(entry.document_id),
                    version_id=str(entry.version_id),
                    action=entry.action,
                    target_kind=entry.target.kind,
                    target_id=str(entry.target.id) if entry.target.id else None,
                    expected_revision=entry.expected_revision,
                )
            )
        op.target_id, op.phase = batch.id, "items"
        record_result(
            db, op, aggregate_kind="scope_change_batch", revision=batch.revision, result="accepted"
        )
        db.commit()
    batch_id, operation_id = op.target_id, op.id
    if op.state == "applied":
        return op, resource(db, ScopeChangeBatch, batch_id)
    # Each item is a full independent approval submission transaction.
    for item in items(db, batch_id):
        if item.state != "queued":
            continue
        item_id = item.id
        try:
            current = require_employee(db, ctx.user_id, ctx.request_id)
            command = ApprovalCreate(
                action=item.action,
                version_id=item.version_id,
                targets=[ScopeTarget(kind=item.target_kind, id=item.target_id)],
            )
            child = approvals.submit(
                db,
                settings,
                current,
                item.document_id,
                command,
                f"batch-submit:{operation_id}:{item.id}",
                etag(item.expected_revision),
            )
            lock_installation(db)
            item = resource(db, ScopeChangeItem, item_id)
            item.approval_request_id = child.target_id
            item.approval_target_id = approvals.targets(db, child.target_id)[0].id
            item.state, item.safe_error = "pending", None
            resource(db, ScopeChangeBatch, batch_id).revision += 1
            db.commit()
        except ApiError as exc:
            fail_item(db, ctx.user_id, ctx.request_id, item_id, exc.code)
        except SQLAlchemyError:
            # The durable queued item resumes with the same child key after storage recovers.
            db.rollback()
            raise ApiError(
                503,
                "DEPENDENCY_UNAVAILABLE",
                "Batch progress is durable; query and resume the original command.",
            ) from None
    lock_installation(db)
    op = resource(db, Operation, operation_id)
    op.state, op.phase = "applied", "items_submitted"
    batch = resource(db, ScopeChangeBatch, batch_id)
    record_result(
        db, op, aggregate_kind="scope_change_batch", revision=batch.revision, result="completed"
    )
    db.commit()
    return op, batch


def decide(db, settings, ctx, batch_id, payload, key):
    op, replay = begin_command(
        db,
        settings,
        actor_id=ctx.user_id,
        method="POST",
        resource=f"/api/v1/scope-change-batches/{batch_id}/decisions",
        key=key,
        payload=payload,
        action="scope_batch.decide",
        request_id=ctx.request_id,
        authorize=lambda: require_employee(db, ctx.user_id, ctx.request_id),
    )
    if not replay:
        require_batch(db, settings, require_employee(db, ctx.user_id, ctx.request_id), batch_id)
    selected = {i.id: i for i in items(db, batch_id)}
    if any(str(e.item_id) not in selected for e in payload.items):
        documents.unavailable()
    operation_id = op.id
    if replay and op.state == "applied":
        completed = db.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == op.id,
                OutboxEvent.event_type == "scope_batch.decide.completed",
            )
        )
        return (
            op,
            resource(db, ScopeChangeBatch, batch_id),
            completed.payload.get("item_results", {}) if completed else {},
        )
    if not replay:
        op.target_id, op.phase = batch_id, "items"
        record_result(
            db,
            op,
            aggregate_kind="scope_change_batch",
            revision=resource(db, ScopeChangeBatch, batch_id).revision,
            result="accepted",
        )
        db.commit()
    results = {}
    for entry in payload.items:
        item_id = str(entry.item_id)
        try:
            current = require_employee(db, ctx.user_id, ctx.request_id)
            i = resource(db, ScopeChangeItem, item_id)
            if not item_allowed(db, settings, current, i):
                # Terminal items visible to the batch owner are reported, never replayed.
                terminal = item_state(db, i)
                results[i.id] = (
                    terminal
                    if i.id
                    in {
                        v.id
                        for v in visible_items(
                            db, settings, current, resource(db, ScopeChangeBatch, batch_id)
                        )
                    }
                    and terminal in {"applied", "rejected", "cancelled", "conflict"}
                    else "ACTION_FORBIDDEN"
                )
                continue
            command = ApprovalDecisionCreate(
                target_item_ids=[i.approval_target_id],
                decision=payload.decision,
                reason=payload.reason,
                public_content_checked=payload.public_content_checked,
            )
            child = approvals.decide(
                db,
                settings,
                current,
                i.approval_request_id,
                command,
                f"batch-decide:{operation_id}:{i.id}",
                etag(entry.expected_revision),
            )
            results[i.id] = child.safe_error or item_state(
                db, resource(db, ScopeChangeItem, item_id)
            )
        except ApiError as exc:
            db.rollback()
            results[item_id] = exc.code
        except SQLAlchemyError:
            db.rollback()
            results[item_id] = "DEPENDENCY_UNAVAILABLE"
    lock_installation(db)
    batch = resource(db, ScopeChangeBatch, batch_id)
    op = resource(db, Operation, operation_id)
    if op.state != "applied" and "DEPENDENCY_UNAVAILABLE" not in results.values():
        op.state, op.phase = "applied", "items_decided"
        batch.revision += 1
        record_result(
            db, op, aggregate_kind="scope_change_batch", revision=batch.revision, result="completed"
        )
        completed = db.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == op.id,
                OutboxEvent.event_type == "scope_batch.decide.completed",
            )
        )
        completed.payload = {**completed.payload, "item_results": results}
        db.commit()
    return op, batch, results
