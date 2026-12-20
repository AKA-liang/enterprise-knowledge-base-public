"""Restrictive changes and recovery bind retained scopes, never a recycled private state."""

import json

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents, version_reviews
from app.restart.content import read_verified
from app.restart.models import (
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    Department,
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    OutboxEvent,
)

ACTIONS = {"revoke_scope", "unlist", "restore"}


def last_unlist(db, document_id):
    return db.scalar(
        select(DocumentLifecycleEvent)
        .where(
            DocumentLifecycleEvent.document_id == document_id,
            DocumentLifecycleEvent.action == "unlist",
        )
        .order_by(DocumentLifecycleEvent.document_revision.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


def scope_facts(db, doc):
    return [
        {
            "grant_id": g.id,
            "kind": g.target_kind,
            "id": g.department_id or g.customer_unit_id or g.customer_user_id,
            "state": g.state,
            "revision": g.revision,
        }
        for g in db.scalars(
            select(DocumentGrant)
            .where(DocumentGrant.document_id == doc.id)
            .order_by(DocumentGrant.id)
        )
    ]


def zero_scope_source_restore(db, doc):
    if doc.origin_kind not in {"oa", "project", "website"} or doc.lifecycle != "unlisted":
        return False
    event = last_unlist(db, doc.id)
    return bool(event) and not any(
        any(
            fact["grant_id"] == grant.id and fact["state"] in {"active", "suspended_unlisted"}
            for fact in event.before_scopes
        )
        for grant in documents.live_grants(db, doc.id, ("suspended_unlisted",))
    )


def recovery_route(db, event, requested):
    # A prior cross-scope unlisting remains company-owned even after partial recovery.
    if event.review_route == "company":
        return "company", None
    department = db.get(Department, event.department_id, populate_existing=True)
    if (
        department
        and department.status == "active"
        and all(
            kind == "department" and target_id == event.department_id
            for kind, target_id in requested
        )
    ):
        return "department", event.department_id
    return "company", None


def request_route(db, req):
    event = last_unlist(db, req.document_id)
    if not event or event.id != req.basis.get("unlist_event_id"):
        return None
    if req.basis.get("zero_scope_restore"):
        return (
            ("company", None)
            if zero_scope_source_restore(db, db.get(Document, req.document_id))
            else None
        )
    return recovery_route(db, event, req.basis["requested_targets"])


def reviewer(db, context, req):
    route = request_route(db, req)
    return bool(
        context.kind == "employee"
        and route
        and (
            context.has_role("department_knowledge_admin", route[1])
            if route[0] == "department"
            else context.has_role("company_knowledge_admin")
        )
    )


def common_basis(db, doc):
    from app.restart.approvals import basis

    return {**basis(db, doc), "current_version_id": doc.current_version_id}


def require_submission(db, context, doc, payload):
    from app.restart import approvals

    zero_scope = payload.action == "restore" and not payload.targets
    if zero_scope and not zero_scope_source_restore(db, doc):
        raise ApiError(400, "VALIDATION_ERROR", "Recovery requires valid retained targets.")
    if (
        context.kind != "employee"
        or (not doc.first_shared_at and not zero_scope)
        or doc.lifecycle not in {"available", "unlisted"}
        or not approvals.owner_active(db, doc)
        or (
            not documents.maintains(db, context, doc)
            and not documents.responsible_admin(db, context, doc)
        )
        or (zero_scope and not context.has_role("company_knowledge_admin"))
    ):
        documents.unavailable()
    if payload.action == "restore" and doc.origin_kind in {"oa", "project", "website"}:
        from app.restart.sources import source_restoration

        source_restoration(db, doc, str(payload.version_id))
    elif str(payload.version_id) != doc.current_version_id:
        raise ApiError(409, "REVIEW_BASIS_CHANGED", "This action must bind the current version.")
    if payload.action == "unlist":
        if doc.lifecycle != "available":
            raise ApiError(409, "DOCUMENT_ALREADY_UNLISTED", "The document is already unlisted.")
        retained = db.scalar(
            select(DocumentGrant.id)
            .where(
                DocumentGrant.document_id == doc.id,
                DocumentGrant.state.in_(["active", "suspended_unlisted"]),
            )
            .limit(1)
        )
        if not retained:
            raise ApiError(
                409,
                "NO_RETAINED_SCOPE",
                "No retained scope can be paused; retain zero-scope company governance.",
            )
        return
    event = last_unlist(db, doc.id) if payload.action == "restore" else None
    for target in payload.targets:
        target_id = str(target.id) if target.id else None
        if not approvals.current_target(db, target.kind, target_id):
            raise ApiError(409, "TARGET_INVALID", "The requested target is unavailable.")
        grant = approvals.grant_for(db, doc.id, target.kind, target_id)
        if payload.action == "revoke_scope":
            if not grant or grant.state not in {"active", "suspended_unlisted"}:
                raise ApiError(
                    409, "SCOPE_NOT_GRANTED", "This target has no retained grant to revoke."
                )
        elif (
            not event
            or not grant
            or grant.state != "suspended_unlisted"
            or not any(
                fact["grant_id"] == grant.id and fact["state"] in {"active", "suspended_unlisted"}
                for fact in event.before_scopes
            )
        ):
            raise ApiError(
                409,
                "SCOPE_NOT_SUSPENDED",
                "Recovery requires a scope paused by the latest unlisting.",
            )


def basis_valid(db, req, doc, target):
    from app.restart import approvals

    if req.action == "unlist":
        return doc.lifecycle == "available" and req.basis["whole"] == json.loads(
            json.dumps(version_reviews.snapshot(db, doc))
        )
    if doc.lifecycle not in {"available", "unlisted"} or req.basis["current"] != common_basis(
        db, doc
    ):
        return False
    if not req.basis.get("zero_scope_restore") and target.basis != approvals.target_basis(
        db, doc, target.target_kind, target.target_id
    ):
        return False
    if req.action == "restore":
        if doc.origin_kind in {"oa", "project", "website"}:
            from app.restart.sources import source_restoration

            try:
                source_restoration(db, doc, req.version_id)
            except ApiError:
                return False
        route = request_route(db, req)
        return bool(route and list(route) == req.basis["restore_route"])
    return req.basis["lifecycle"] == doc.lifecycle


def ready(db, settings, req, doc):
    from app.restart.models import DocumentVersion

    if req.action in {"unlist", "revoke_scope"}:
        # Reducing access must remain possible while the original is isolated or unprocessed.
        return True
    version = db.get(DocumentVersion, req.version_id, populate_existing=True)
    return bool(
        (
            doc.current_version_id == req.version_id
            or doc.origin_kind in {"oa", "project", "website"}
        )
        and documents.safe_version(db, settings, version)
        and version_reviews.generation_ready(db, settings, req.version_id, req.generation_id)
    )


def submit(db, settings, context, doc, payload, op):
    from app.restart import approvals

    requested = [(t.kind, str(t.id) if t.id else None) for t in payload.targets]
    for kind, target_id in requested or [("document", doc.id)]:
        duplicate = db.scalar(
            select(ApprovalTarget.id)
            .join(ApprovalRequest)
            .where(
                ApprovalRequest.document_id == doc.id,
                ApprovalTarget.target_kind == kind,
                ApprovalTarget.target_id == target_id,
                ApprovalTarget.state.in_(approvals.PENDING),
                *([ApprovalRequest.action == "unlist"] if payload.action == "unlist" else []),
            )
            .limit(1)
        )
        if duplicate:
            raise ApiError(409, "APPROVAL_IN_PROGRESS", "This target has an unfinished request.")
    facts = {"current": common_basis(db, doc), "lifecycle": doc.lifecycle}
    if payload.action == "unlist":
        facts["whole"] = version_reviews.snapshot(db, doc)
    elif payload.action == "restore":
        event = last_unlist(db, doc.id)
        facts.update(
            unlist_event_id=event.id,
            requested_targets=requested,
            restore_route=["company", None]
            if not requested
            else list(recovery_route(db, event, requested)),
            zero_scope_restore=not requested,
        )
    req = ApprovalRequest(
        document_id=doc.id,
        version_id=str(payload.version_id),
        generation_id=doc.current_generation_id,
        action=payload.action,
        submitted_by=context.user_id,
        state="waiting_ready",
        basis_revision=doc.revision,
        basis=facts,
    )
    db.add(req)
    if req.action == "restore" and doc.origin_kind in {"oa", "project", "website"}:
        from app.restart.sources import source_restoration

        req.generation_id = source_restoration(db, doc, req.version_id).generation_id
    db.flush()
    req.state = "pending" if ready(db, settings, req, doc) else "waiting_ready"
    for kind, target_id in requested or [("document", doc.id)]:
        db.add(
            ApprovalTarget(
                request_id=req.id,
                target_kind=kind,
                target_id=target_id,
                state=req.state,
                review_route=(
                    facts["restore_route"][0]
                    if payload.action == "restore"
                    else version_reviews.route(db, doc)[0]
                    if kind == "document"
                    else "department"
                    if kind == "department"
                    else "company"
                ),
                basis=approvals.target_basis(db, doc, kind, target_id)
                if kind != "document"
                else {},
            )
        )
    return req


def invalidate_after_unlist(db, doc, req, op):
    from app.restart import approvals

    for other in db.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.document_id == doc.id,
            ApprovalRequest.id != req.id,
            ApprovalRequest.state.in_(["waiting_ready", "pending", "partial"]),
        )
    ):
        for target in approvals.targets(db, other.id):
            if target.state in approvals.PENDING:
                approvals.transition(db, other, target, "stale", op)
        version_reviews.release(db, other, "stale")


def apply(db, settings, req, doc, target, op):
    from app.restart import approvals
    from app.restart.models import DocumentVersion

    before = scope_facts(db, doc)
    event_action = {
        "unlist": "document.unlisted",
        "restore": "document.restored",
        "revoke_scope": "document.scope_revoked",
    }[req.action]
    if req.action == "unlist":
        route = version_reviews.route(db, doc)
        for grant in db.scalars(
            select(DocumentGrant).where(
                DocumentGrant.document_id == doc.id, DocumentGrant.state == "active"
            )
        ):
            grant.state, grant.revision = "suspended_unlisted", grant.revision + 1
        doc.lifecycle = "unlisted"
    else:
        grant = approvals.grant_for(db, doc.id, target.target_kind, target.target_id)
        if req.action == "restore":
            read_verified(db, settings, db.get(DocumentVersion, req.version_id))
            if doc.origin_kind in {"oa", "project", "website"}:
                from app.restart import sources

                candidate = sources.source_restoration(db, doc, req.version_id)
                identity, row = sources.current_ready(db, doc)
                sources.activate_document(db, row, identity, doc, candidate)
            if not req.basis.get("zero_scope_restore"):
                grant.state, grant.activation_request_id = "active", req.id
            doc.lifecycle = "available"
            route = tuple(req.basis["restore_route"])
        else:
            grant.state = "revoked"
        if grant:
            grant.revision += 1
    doc.revision += 1
    doc.authorization_revision += 1
    db.flush()
    if req.action in {"unlist", "restore"}:
        db.add(
            DocumentLifecycleEvent(
                document_id=doc.id,
                version_id=req.version_id,
                document_revision=doc.revision,
                action=req.action,
                before_scopes=before,
                after_scopes=scope_facts(db, doc),
                review_route=route[0],
                department_id=route[1],
                unlist_event_id=req.basis.get("unlist_event_id"),
                approval_request_id=req.id,
                operation_id=op.id,
                actor_id=op.actor_user_id,
            )
        )
    db.add(
        AuditEvent(
            actor_kind="employee",
            actor_user_id=op.actor_user_id,
            action=event_action + ".applied",
            resource_ref="/api/v1/documents/{document_id}",
            target_id=doc.id,
            operation_id=op.id,
            request_id=op.request_id,
            result="applied",
        )
    )
    db.add(
        OutboxEvent(
            aggregate_kind="document",
            aggregate_id=doc.id,
            aggregate_revision=doc.revision,
            event_type=event_action + ".applied",
            operation_id=op.id,
            payload={
                "document_id": doc.id,
                "version_id": req.version_id,
                "request_id": req.id,
                "target_item_id": target.id,
            },
        )
    )
    db.flush()
    if req.action == "unlist":
        invalidate_after_unlist(db, doc, req, op)
