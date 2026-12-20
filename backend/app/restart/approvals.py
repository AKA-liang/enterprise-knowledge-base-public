"""Current-authority scope and whole-version reviews under the installation lock."""

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.approval_schemas import (
    ApprovalTargetView,
    ApprovalView,
    DecisionView,
    ReviewTarget,
)
from app.restart.commands import begin_command, check_etag, record_result
from app.restart.context import current_context, refresh_context
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    CustomerUnit,
    Department,
    Document,
    DocumentGrant,
    DocumentVersion,
    IndexGeneration,
    OutboxEvent,
    ProcessingPolicy,
    User,
    now,
)
from app.restart.service import resource

PENDING = {"waiting_ready", "pending"}


def require_actor(db, context):
    current = refresh_context(db, context)
    if current.kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "An employee account is required.")
    return current


def targets(db, request_id):
    return list(
        db.scalars(
            select(ApprovalTarget)
            .where(ApprovalTarget.request_id == request_id)
            .order_by(ApprovalTarget.id)
        )
    )


def aggregate_state(rows):
    states = {t.state for t in rows}
    if len(states) == 1:
        state = next(iter(states))
        return "cancelled" if state.startswith("cancelled_") else state
    if states <= PENDING:
        return "waiting_ready" if "waiting_ready" in states else "pending"
    return "partial"


def update_state(db, req):
    req.state = aggregate_state(targets(db, req.id))


def current_target(db, kind, target_id):
    if kind == "document":
        row = db.get(Document, target_id, populate_existing=True)
        return bool(row and row.lifecycle in {"available", "unlisted"})
    if kind in {"company", "public"}:
        return True
    model = {"department": Department, "customer_unit": CustomerUnit, "customer_account": User}[
        kind
    ]
    row = db.get(model, target_id, populate_existing=True)
    return bool(
        row
        and row.status == "active"
        and (kind != "customer_account" or row.account_kind == "customer")
    )


def role_allowed(context, target, db=None, doc=None):
    req = db.get(ApprovalRequest, target.request_id) if db is not None else None
    if req and req.action == "restore":
        from app.restart.lifecycle_reviews import reviewer

        return reviewer(db, context, req)
    if target.target_kind == "document":
        from app.restart.version_reviews import reviewer

        return reviewer(db, context, doc)
    return context.kind == "employee" and (
        context.has_role("department_knowledge_admin", target.target_id)
        if target.target_kind == "department"
        else context.has_role("company_knowledge_admin")
    )


def owner_active(db, doc):
    if doc.first_shared_at is not None or not doc.personal_owner_id:
        return True
    owner = db.get(User, doc.personal_owner_id, populate_existing=True)
    return bool(owner and owner.status == "active")


def basis(db, doc):
    policy = db.get(ProcessingPolicy, doc.id, populate_existing=True)
    return {
        "maintainer_id": doc.maintainer_id,
        "policy_revision": policy.revision if policy else None,
        "generation_id": doc.current_generation_id,
    }


def grant_for(db, document_id, kind, target_id):
    column = {
        "department": DocumentGrant.department_id,
        "customer_unit": DocumentGrant.customer_unit_id,
        "customer_account": DocumentGrant.customer_user_id,
    }.get(kind)
    query = select(DocumentGrant).where(
        DocumentGrant.document_id == document_id, DocumentGrant.target_kind == kind
    )
    if column is not None:
        query = query.where(column == target_id)
    return db.scalar(query.execution_options(populate_existing=True))


def target_basis(db, doc, kind, target_id):
    grant = grant_for(db, doc.id, kind, target_id)
    model = {"department": Department, "customer_unit": CustomerUnit, "customer_account": User}.get(
        kind
    )
    target = db.get(model, target_id, populate_existing=True) if model else None
    return {
        "grant_revision": grant.revision if grant else None,
        "grant_state": grant.state if grant else None,
        "target_revision": target.revision if target else None,
    }


def basis_valid(db, req, doc, target):
    if req.action in {"revoke_scope", "unlist", "restore"}:
        from app.restart.lifecycle_reviews import basis_valid as lifecycle_basis_valid

        return lifecycle_basis_valid(db, req, doc, target)
    if req.action != "open_scope":
        from app.restart.version_reviews import basis_valid as whole_basis_valid

        return whole_basis_valid(db, req, doc)
    return (
        doc.lifecycle == "available"
        and owner_active(db, doc)
        and doc.current_version_id in {None, req.version_id}
        and {k: v for k, v in req.basis.items() if k != "generation_id"}
        == {k: v for k, v in basis(db, doc).items() if k != "generation_id"}
        and req.basis.get("generation_id") in {None, doc.current_generation_id}
        and target.basis == target_basis(db, doc, target.target_kind, target.target_id)
    )


def ready(db, settings, req, doc):
    if req.action in {"revoke_scope", "unlist", "restore"}:
        from app.restart.lifecycle_reviews import ready as lifecycle_ready

        return lifecycle_ready(db, settings, req, doc)
    if req.action != "open_scope":
        from app.restart.version_reviews import ready as whole_ready

        return whole_ready(db, settings, req, doc)
    version = db.get(DocumentVersion, req.version_id, populate_existing=True)
    generation = (
        db.get(IndexGeneration, doc.current_generation_id, populate_existing=True)
        if doc.current_generation_id
        else None
    )
    return bool(
        doc.lifecycle == "available"
        and owner_active(db, doc)
        and doc.current_version_id == req.version_id
        and documents.safe_version(db, settings, version)
        and generation
        and generation.version_id == req.version_id
        and generation.state == "ready"
        and (
            settings.environment == "test"
            or generation.profile_ref not in {"test-state-only", "controlled-fixture"}
        )
    )


def can_review(db, settings, context, req, doc, target, *, content=False):
    return (
        target.state in PENDING
        and role_allowed(context, target, db, doc)
        and current_target(db, target.target_kind, target.target_id)
        and (
            doc.lifecycle == "available"
            or req.action in {"restore_version_safety", "restore", "revoke_scope"}
            and doc.lifecycle == "unlisted"
        )
        and owner_active(db, doc)
        and (not content or (basis_valid(db, req, doc, target) and ready(db, settings, req, doc)))
    )


def manager(db, context, req, doc):
    if doc.origin_kind in {"oa", "project", "website"}:
        return documents.responsible_admin(db, context, doc)
    return context.kind == "employee" and (
        context.user_id in {req.submitted_by, doc.maintainer_id}
        or documents.responsible_admin(db, context, doc)
    )


def visible_targets(db, settings, context, req, doc):
    if doc.lifecycle in {"private_isolated", "purging", "purged"} or not owner_active(db, doc):
        return []
    return [
        t
        for t in targets(db, req.id)
        if manager(db, context, req, doc) or can_review(db, settings, context, req, doc, t)
    ]


def require_request(db, settings, context, request_id):
    context = refresh_context(db, context)
    req = resource(db, ApprovalRequest, request_id)
    doc = resource(db, Document, req.document_id)
    if not visible_targets(db, settings, context, req, doc):
        documents.unavailable()
    return req, doc


def review_content_allowed(db, settings, context, document_id, version_id):
    context = refresh_context(db, context)
    if context.kind != "employee":
        return False
    doc = db.get(Document, document_id, populate_existing=True)
    if not doc:
        return False
    for req in db.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.document_id == document_id,
            ApprovalRequest.version_id == version_id,
            ApprovalRequest.state.in_(["waiting_ready", "pending", "partial"]),
        )
    ):
        if any(
            req.action != "restore_version_safety"
            and (doc.lifecycle == "available" or req.action == "restore")
            and documents.safe_version(db, settings, db.get(DocumentVersion, req.version_id))
            and can_review(db, settings, context, req, doc, t, content=True)
            for t in targets(db, req.id)
        ):
            return True
    return False


def view(db, settings, context, req):
    req, doc = require_request(db, settings, context, req.id)
    rows = visible_targets(db, settings, context, req, doc)
    is_ready = ready(db, settings, req, doc) and any(
        t.state in PENDING and basis_valid(db, req, doc, t) for t in rows
    )
    version = db.get(DocumentVersion, req.version_id)
    return ApprovalView(
        id=req.id,
        document_id=doc.id,
        version_id=req.version_id,
        title=version.display_title
        if version and (manager(db, context, req, doc) or is_ready)
        else None,
        action=req.action,
        candidate_id=req.candidate_id,
        generation_id=req.generation_id,
        scan_receipt_id=req.scan_receipt_id,
        submitted_by=req.submitted_by,
        state=aggregate_state(rows),
        revision=req.revision,
        basis_revision=req.basis_revision,
        ready=is_ready,
        content_available=bool(
            is_ready
            and req.action != "restore_version_safety"
            and (doc.lifecycle == "available" or req.action == "restore")
            and documents.safe_version(db, settings, version)
        ),
        created_at=req.created_at,
        allowed_actions=["withdraw"]
        if context.user_id == req.submitted_by and any(t.state in PENDING for t in rows)
        else [],
        targets=[
            ApprovalTargetView(
                id=t.id,
                target=ReviewTarget(kind=t.target_kind, id=t.target_id),
                review_route=t.review_route,
                state=t.state,
                revision=t.revision,
                allowed_actions=["approve", "reject"]
                if can_review(db, settings, context, req, doc, t, content=True)
                else [],
                decision=DecisionView.model_validate(d, from_attributes=True)
                if (
                    d := db.scalar(
                        select(ApprovalDecision).where(ApprovalDecision.target_id == t.id)
                    )
                )
                else None,
            )
            for t in rows
        ],
    )


def require_submitter(db, context, document_id):
    context = refresh_context(db, context)
    doc = resource(db, Document, document_id)
    if context.kind != "employee" or doc.lifecycle != "available" or not owner_active(db, doc):
        documents.unavailable()
    if not documents.maintains(db, context, doc) and not documents.responsible_admin(
        db, context, doc
    ):
        documents.unavailable()
    return doc


def submit(db, settings, context, document_id, payload, key, if_match, *, route=None):
    route = route or f"/api/v1/documents/{document_id}/approval-requests"
    op, replay = begin_command(
        db,
        settings,
        actor_id=context.user_id,
        method="POST",
        resource=route,
        key=key,
        payload=payload,
        action="approval.submit",
        request_id=context.request_id,
        authorize=lambda: require_actor(db, context),
    )
    if replay:
        return op
    if payload.action in {"revoke_scope", "unlist", "restore"}:
        from app.restart import lifecycle_reviews

        context = require_actor(db, context)
        doc = resource(db, Document, document_id)
        lifecycle_reviews.require_submission(db, context, doc, payload)
        check_etag(if_match, doc.revision)
        req = lifecycle_reviews.submit(db, settings, context, doc, payload, op)
        op.target_id, op.state, op.phase = req.id, "applied", "submitted"
        record_result(
            db, op, aggregate_kind="approval_request", revision=req.revision, result="submitted"
        )
        db.commit()
        return op
    if payload.action != "open_scope":
        from app.restart import version_reviews

        context = require_actor(db, context)
        doc = resource(db, Document, document_id)
        version_reviews.require_submission(db, context, doc, payload)
        check_etag(if_match, doc.revision)
        req = version_reviews.submit(db, settings, context, doc, payload, op)
        op.target_id, op.state, op.phase = req.id, "applied", "submitted"
        record_result(
            db, op, aggregate_kind="approval_request", revision=req.revision, result="submitted"
        )
        db.commit()
        return op
    doc = require_submitter(db, context, document_id)
    check_etag(if_match, doc.revision)
    version = resource(db, DocumentVersion, str(payload.version_id))
    if version.document_id != doc.id:
        documents.unavailable()
    if doc.current_version_id not in {None, version.id}:
        raise ApiError(
            409, "REVIEW_BASIS_CHANGED", "First publication requires the current version."
        )
    # Retained grant rows prove the department prerequisite even after that scope is revoked.
    department_published = db.scalar(
        select(DocumentGrant.id)
        .where(DocumentGrant.document_id == doc.id, DocumentGrant.target_kind == "department")
        .limit(1)
    )
    if (
        doc.personal_owner_id
        and not department_published
        and any(t.kind != "department" for t in payload.targets)
    ):
        raise ApiError(
            409,
            "DEPARTMENT_PUBLICATION_REQUIRED",
            "Publish personal material to a department first.",
        )
    for target in payload.targets:
        target_id = str(target.id) if target.id else None
        if not current_target(db, target.kind, target_id):
            raise ApiError(409, "TARGET_INVALID", "The requested target is unavailable.")
        grant = grant_for(db, doc.id, target.kind, target_id)
        if grant and grant.state == "active":
            raise ApiError(409, "SCOPE_ALREADY_ACTIVE", "This target is already active.")
        if grant and grant.state == "suspended_unlisted":
            raise ApiError(
                409, "SCOPE_REQUIRES_RESTORE", "This paused scope requires recovery review."
            )
        duplicate = db.scalar(
            select(ApprovalTarget.id)
            .join(ApprovalRequest)
            .where(
                ApprovalRequest.document_id == doc.id,
                ApprovalTarget.target_kind == target.kind,
                ApprovalTarget.target_id == target_id,
                ApprovalTarget.state.in_(PENDING),
            )
            .limit(1)
        )
        if duplicate:
            raise ApiError(
                409, "APPROVAL_IN_PROGRESS", "This target already has an unfinished request."
            )
    req = ApprovalRequest(
        document_id=doc.id,
        version_id=version.id,
        submitted_by=context.user_id,
        state="waiting_ready",
        basis_revision=doc.revision,
        basis=basis(db, doc),
    )
    db.add(req)
    db.flush()
    req.state = "pending" if ready(db, settings, req, doc) else "waiting_ready"
    for target in payload.targets:
        target_id = str(target.id) if target.id else None
        db.add(
            ApprovalTarget(
                request_id=req.id,
                target_kind=target.kind,
                target_id=target_id,
                review_route="department" if target.kind == "department" else "company",
                state=req.state,
                basis=target_basis(db, doc, target.kind, target_id),
            )
        )
    op.target_id, op.state, op.phase = req.id, "applied", "submitted"
    record_result(
        db, op, aggregate_kind="approval_request", revision=req.revision, result="submitted"
    )
    db.commit()
    return op


def transition(db, req, target, state, op):
    target.state, target.revision = state, target.revision + 1
    req.revision += 1
    db.add(
        AuditEvent(
            actor_kind="employee" if op.actor_user_id else "system",
            actor_user_id=op.actor_user_id,
            action="approval.target." + state,
            resource_ref="/api/v1/approval-requests/{request_id}",
            target_id=target.id,
            operation_id=op.id,
            request_id=op.request_id,
            result=state,
        )
    )
    db.add(
        OutboxEvent(
            aggregate_kind="approval_request",
            aggregate_id=req.id,
            aggregate_revision=req.revision,
            event_type="approval.target." + state,
            operation_id=op.id,
            payload={
                "request_id": req.id,
                "target_item_id": target.id,
                "state": state,
                "version_id": req.version_id,
            },
        )
    )
    db.flush()
    update_state(db, req)


def scopes(db, doc):
    return [
        {"kind": g.target_kind, "id": g.department_id or g.customer_unit_id or g.customer_user_id}
        for g in documents.live_grants(db, doc.id)
    ]


def commit_grant(db, req, doc, target):
    grant = grant_for(db, doc.id, target.target_kind, target.target_id)
    if grant is None:
        grant = DocumentGrant(
            document_id=doc.id,
            target_kind=target.target_kind,
            department_id=target.target_id if target.target_kind == "department" else None,
            customer_unit_id=target.target_id if target.target_kind == "customer_unit" else None,
            customer_user_id=target.target_id if target.target_kind == "customer_account" else None,
            state="active",
            activation_request_id=req.id,
        )
        db.add(grant)
    else:
        grant.state, grant.activation_request_id = "active", req.id
        grant.revision += 1
    if doc.first_shared_at is None:
        doc.first_shared_at = now()
    doc.revision += 1
    doc.authorization_revision += 1
    db.flush()


def decide(db, settings, context, request_id, payload, key, if_match, *, route=None):
    route = route or f"/api/v1/approval-requests/{request_id}/decisions"
    op, replay = begin_command(
        db,
        settings,
        actor_id=context.user_id,
        method="POST",
        resource=route,
        key=key,
        payload=payload,
        action="approval.decide",
        request_id=context.request_id,
        authorize=lambda: require_actor(db, context),
    )
    if replay:
        return op
    context = current_context(db, context.user_id, context.request_id)
    req, doc = require_request(db, settings, context, request_id)
    check_etag(if_match, req.revision)
    selected = [resource(db, ApprovalTarget, str(i)) for i in payload.target_item_ids]
    if any(t.request_id != req.id for t in selected):
        documents.unavailable()
    if any(not role_allowed(context, t, db, doc) for t in selected):
        raise ApiError(
            403,
            "ACTION_FORBIDDEN",
            "A current reviewer role for every selected target is required.",
        )
    if any(t.state not in PENDING for t in selected):
        raise ApiError(409, "REQUEST_NOT_PENDING", "A selected target has already been handled.")
    op.target_id = req.id
    # Persist invalidation independently of returning a conflict; no stale decision is recorded.
    error = None
    for t in selected:
        if not current_target(db, t.target_kind, t.target_id):
            transition(db, req, t, "cancelled_target_invalid", op)
            error = "TARGET_INVALID"
        elif not basis_valid(db, req, doc, t):
            transition(db, req, t, "stale", op)
            if req.action != "open_scope":
                from app.restart.version_reviews import release

                release(db, req, "stale")
            error = "REVIEW_BASIS_CHANGED"
    if error:
        op.state, op.phase, op.safe_error = "failed", "invalidated", error
    else:
        if not ready(db, settings, req, doc):
            raise ApiError(
                409, "VERSION_NOT_READY", "A current safe, processed version is required."
            )
        if (
            payload.decision == "approve"
            and (
                req.action in {"open_scope", "restore"}
                and any(t.target_kind == "public" for t in selected)
                or req.action == "activate_version"
                and any(g.target_kind == "public" for g in documents.live_grants(db, doc.id))
            )
            and not payload.public_content_checked
        ):
            raise ApiError(
                400, "PUBLIC_REVIEW_REQUIRED", "Confirm the public content and redaction review."
            )
        for t in selected:
            before = scopes(db, doc)
            if payload.decision == "approve":
                if req.action == "open_scope":
                    commit_grant(db, req, doc, t)
                elif req.action in {"revoke_scope", "unlist", "restore"}:
                    from app.restart.lifecycle_reviews import apply

                    apply(db, settings, req, doc, t, op)
                else:
                    from app.restart.version_reviews import apply

                    apply(db, settings, req, doc, op)
            elif req.action != "open_scope":
                from app.restart.version_reviews import release

                release(db, req, "rejected")
            db.add(
                ApprovalDecision(
                    request_id=req.id,
                    target_id=t.id,
                    decision=payload.decision,
                    actor_id=context.user_id,
                    operation_id=op.id,
                    reason=payload.reason,
                    public_content_checked=payload.public_content_checked
                    if req.action in {"open_scope", "restore"}
                    and t.target_kind == "public"
                    or req.action == "activate_version"
                    and any(g.target_kind == "public" for g in documents.live_grants(db, doc.id))
                    else False,
                    basis_revision=req.basis_revision,
                    before_scopes=before,
                    after_scopes=scopes(db, doc),
                )
            )
            transition(db, req, t, "applied" if payload.decision == "approve" else "rejected", op)
        op.state, op.phase = "applied", "decided"
    record_result(db, op, aggregate_kind="approval_request", revision=req.revision, result=op.state)
    db.commit()
    return op


def withdraw(db, settings, context, request_id, payload, key, if_match):
    def authorize():
        req, _ = require_request(db, settings, context, request_id)
        if req.submitted_by != context.user_id:
            raise ApiError(
                403, "ACTION_FORBIDDEN", "Only the submitter can withdraw unfinished targets."
            )

    op, replay = begin_command(
        db,
        settings,
        actor_id=context.user_id,
        method="POST",
        resource=f"/api/v1/approval-requests/{request_id}/withdraw",
        key=key,
        payload=payload,
        action="approval.withdraw",
        request_id=context.request_id,
        authorize=lambda: require_actor(db, context),
    )
    if replay:
        return op
    authorize()
    req, _ = require_request(db, settings, context, request_id)
    check_etag(if_match, req.revision)
    rows = [t for t in targets(db, req.id) if t.state in PENDING]
    if not rows:
        raise ApiError(409, "REQUEST_NOT_PENDING", "No unfinished target remains.")
    for t in rows:
        transition(db, req, t, "withdrawn", op)
    if req.action != "open_scope":
        from app.restart.version_reviews import release

        release(db, req, "withdrawn")
    op.target_id, op.state, op.phase = req.id, "applied", "withdrawn"
    record_result(
        db, op, aggregate_kind="approval_request", revision=req.revision, result="withdrawn"
    )
    db.commit()
    return op


def cancel_targets(db, op, *, department_id=None, owner_id=None, target_kind=None, target_id=None):
    """Called inside the same status transaction; reactivation cannot revive these rows."""
    query = (
        select(ApprovalTarget)
        .join(ApprovalRequest)
        .join(Document, ApprovalRequest.document_id == Document.id)
        .where(ApprovalTarget.state.in_(PENDING))
    )
    if department_id or target_kind:
        query = query.where(
            ApprovalTarget.target_kind == (target_kind or "department"),
            ApprovalTarget.target_id == (target_id or department_id),
        )
    else:
        query = query.where(
            Document.personal_owner_id == owner_id, Document.first_shared_at.is_(None)
        )
    for t in db.scalars(query):
        req = resource(db, ApprovalRequest, t.request_id)
        transition(
            db,
            req,
            t,
            "cancelled_target_invalid"
            if department_id or target_kind
            else "cancelled_owner_inactive",
            op,
        )


def refresh_waiting(db, settings, document_id, op):
    doc = resource(db, Document, document_id)
    for req in db.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.document_id == doc.id,
            ApprovalRequest.state.in_(["waiting_ready", "partial"]),
        )
    ):
        if req.action != "open_scope":
            from app.restart.version_reviews import bind_ready

            bind_ready(db, settings, req)
        if ready(db, settings, req, doc):
            for t in targets(db, req.id):
                if (
                    t.state == "waiting_ready"
                    and basis_valid(db, req, doc, t)
                    and current_target(db, t.target_kind, t.target_id)
                ):
                    transition(db, req, t, "pending", op)
