"""Whole-version decisions bind current responsibility, artifacts and safety evidence."""

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents, intake
from app.restart.content import read_verified
from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    DocumentGrant,
    DocumentVersion,
    FileObject,
    FileTask,
    IndexGeneration,
    OutboxEvent,
    ScanReceipt,
    VersionCandidate,
    VersionSafetyState,
)
from app.restart.service import resource


def route(db, doc):
    return documents.governance_route(db, doc)


def reviewer(db, context, doc):
    kind, scope = route(db, doc)
    return context.kind == "employee" and (
        context.user_id == scope
        if kind == "personal"
        else context.has_role("department_knowledge_admin", scope)
        if kind == "department"
        else context.has_role("company_knowledge_admin")
    )


def snapshot(db, doc):
    from app.restart.approvals import basis

    return {
        **basis(db, doc),
        "current_version_id": doc.current_version_id,
        "lifecycle": doc.lifecycle,
        "route": list(route(db, doc)),
        "scopes": sorted(
            (
                g.target_kind,
                g.department_id or g.customer_unit_id or g.customer_user_id or "",
                g.state,
                g.revision,
            )
            for g in db.scalars(select(DocumentGrant).where(DocumentGrant.document_id == doc.id))
        ),
        "live_scope_ids": sorted(g.id for g in documents.live_grants(db, doc.id)),
    }


def generation_ready(db, settings, version_id, generation_id):
    generation = (
        db.get(IndexGeneration, generation_id, populate_existing=True) if generation_id else None
    )
    return bool(
        generation
        and generation.version_id == version_id
        and generation.state == "ready"
        and (
            settings.environment == "test"
            or generation.profile_ref not in {"test-state-only", "controlled-fixture"}
        )
    )


def latest_receipt(db, version):
    safety = db.get(VersionSafetyState, version.id, populate_existing=True)
    if safety and safety.latest_receipt_id:
        return db.get(ScanReceipt, safety.latest_receipt_id, populate_existing=True)
    return None


def recovery_receipt(db, settings, version):
    safety = db.get(VersionSafetyState, version.id, populate_existing=True)
    receipt = latest_receipt(db, version)
    infection = (
        db.get(ScanReceipt, safety.effective_receipt_id, populate_existing=True)
        if safety and safety.effective_receipt_id
        else None
    )
    obj = (
        db.get(FileObject, version.object_id, populate_existing=True) if version.object_id else None
    )
    pending = db.scalar(
        select(FileTask.id)
        .where(
            FileTask.version_id == version.id,
            FileTask.phase == "scan",
            FileTask.state.in_(["queued", "running"]),
        )
        .limit(1)
    )
    valid = bool(
        safety
        and safety.state == "isolated"
        and receipt
        and infection
        and receipt.id != infection.id
        and receipt.scanned_at >= infection.scanned_at
        and receipt.result == "passed"
        and receipt.revoked_at is None
        and receipt.policy_revision == settings.scan_policy_revision
        and (
            receipt.evidence_kind == "real"
            or settings.environment == "test"
            and receipt.evidence_kind == "test"
        )
        and obj
        and obj.admission_state == "accepted"
        and not obj.purged_at
        and obj.storage_ref
        and receipt.object_id == obj.id
        and receipt.sha256 == obj.sha256
        and receipt.size == obj.size
        and not pending
    )
    return receipt if valid else None


def version_visible(db, context, doc, version):
    candidate = db.scalar(
        select(VersionCandidate).where(VersionCandidate.version_id == version.id).limit(1)
    )
    return (
        version.id == doc.current_version_id
        or documents.history_allowed(db, context, doc)
        or bool(candidate and documents.candidate_allowed(db, context, doc, candidate))
    )


def require_submission(db, context, doc, payload):
    from app.restart.approvals import owner_active

    if (
        context.kind != "employee"
        or doc.lifecycle in {"private_isolated", "purging", "purged"}
        or not owner_active(db, doc)
    ):
        documents.unavailable()
    if doc.origin_kind in {"oa", "project", "website"} and not documents.responsible_admin(
        db, context, doc
    ):
        documents.unavailable()
    private_owner = doc.first_shared_at is None and doc.personal_owner_id == context.user_id
    if (
        payload.action == "restore_version_safety"
        and doc.first_shared_at is None
        and doc.personal_owner_id
        and not private_owner
    ):
        documents.unavailable()
    if (
        not private_owner
        and context.user_id != doc.maintainer_id
        and not documents.responsible_admin(db, context, doc)
        and not reviewer(db, context, doc)
    ):
        documents.unavailable()
    version = resource(db, DocumentVersion, str(payload.version_id))
    if version.document_id != doc.id or not version_visible(db, context, doc, version):
        documents.unavailable()
    if payload.action == "activate_version":
        if doc.origin_kind in {"manual", "web_saved"}:
            intake.update_allowed(db, context, doc)
        else:
            from app.restart.sources import require_ready_candidate

            require_ready_candidate(db, doc, str(payload.candidate_id), version.id)
        if doc.first_shared_at is None and doc.personal_owner_id:
            raise ApiError(
                409,
                "PRIVATE_VERSION_AUTO_MANAGED",
                "Unshared personal versions activate through processing.",
            )
        c = resource(db, VersionCandidate, str(payload.candidate_id))
        current = (
            db.get(DocumentVersion, doc.current_version_id) if doc.current_version_id else None
        )
        if (
            c.document_id != doc.id
            or c.version_id != version.id
            or c.origin not in {"manual", "source"}
        ):
            documents.unavailable()
        if c.state in {"activated", "superseded"} or (
            current and version.version_number <= current.version_number
        ):
            raise ApiError(
                409, "CANDIDATE_SUPERSEDED", "The candidate is not newer than the current version."
            )
        competing = db.scalar(
            select(VersionCandidate)
            .where(
                VersionCandidate.document_id == doc.id,
                VersionCandidate.id != c.id,
                VersionCandidate.origin == "manual",
                VersionCandidate.state.in_(intake.BUSY),
            )
            .limit(1)
        )
        if competing:
            raise ApiError(
                409,
                "CANDIDATE_IN_PROGRESS",
                "Another manual candidate occupies this document.",
                {"candidate_id": competing.id},
            )
        return c
    if not version_visible(db, context, doc, version):
        documents.unavailable()
    return None


def basis_valid(db, req, doc):
    from app.restart.approvals import owner_active

    stored = req.basis.get("whole")
    # JSON round-trips tuples as lists; normalize the live snapshot the same way.
    import json

    if not owner_active(db, doc) or stored != json.loads(json.dumps(snapshot(db, doc))):
        return False
    if req.action == "activate_version":
        c = db.get(VersionCandidate, req.candidate_id, populate_existing=True)
        if c and c.origin == "source":
            from app.restart.sources import require_ready_candidate

            try:
                require_ready_candidate(db, doc, c.id, req.version_id)
            except ApiError:
                return False
        return bool(
            c
            and c.document_id == doc.id
            and c.version_id == req.version_id
            and c.state in intake.BUSY
            and (req.generation_id is None or req.generation_id == c.generation_id)
        )
    safety = db.get(VersionSafetyState, req.version_id, populate_existing=True)
    return bool(
        safety
        and safety.state == "isolated"
        and safety.revision == req.basis["safety_revision"]
        and safety.effective_receipt_id == req.basis["isolation_receipt_id"]
        and (safety.latest_receipt_id is None or safety.latest_receipt_id == req.scan_receipt_id)
    )


def ready(db, settings, req, doc):
    version = db.get(DocumentVersion, req.version_id, populate_existing=True)
    if req.action == "restore_version_safety":
        receipt = recovery_receipt(db, settings, version)
        return bool(receipt and receipt.id == req.scan_receipt_id)
    c = db.get(VersionCandidate, req.candidate_id, populate_existing=True)
    return bool(
        c
        and c.state in {"ready", "pending_review"}
        and c.generation_id == req.generation_id
        and documents.safe_version(db, settings, version)
        and generation_ready(db, settings, req.version_id, req.generation_id)
    )


def submit(db, settings, context, doc, payload, op):
    from app.restart import approvals

    c = require_submission(db, context, doc, payload)
    duplicate = db.scalar(
        select(ApprovalRequest.id)
        .where(
            ApprovalRequest.document_id == doc.id,
            ApprovalRequest.action == payload.action,
            ApprovalRequest.version_id == str(payload.version_id),
            ApprovalRequest.state.in_(["waiting_ready", "pending", "partial"]),
        )
        .limit(1)
    )
    if duplicate:
        raise ApiError(
            409, "APPROVAL_IN_PROGRESS", "This version action has an unfinished request."
        )
    facts = {"whole": snapshot(db, doc)}
    if payload.action == "restore_version_safety":
        version = resource(db, DocumentVersion, str(payload.version_id))
        receipt = recovery_receipt(db, settings, version)
        if not receipt or receipt.id != str(payload.scan_receipt_id):
            raise ApiError(
                409, "SCAN_REQUIRED", "A new, current passed receipt after isolation is required."
            )
        safety = db.get(VersionSafetyState, version.id)
        facts.update(
            safety_revision=safety.revision, isolation_receipt_id=safety.effective_receipt_id
        )
    req = ApprovalRequest(
        document_id=doc.id,
        version_id=str(payload.version_id),
        action=payload.action,
        candidate_id=c.id if c else None,
        generation_id=c.generation_id if c else None,
        scan_receipt_id=str(payload.scan_receipt_id) if payload.scan_receipt_id else None,
        submitted_by=context.user_id,
        state="waiting_ready",
        basis_revision=doc.revision,
        basis=facts,
    )
    db.add(req)
    db.flush()
    if c:
        c.state = (
            "pending_review"
            if generation_ready(db, settings, c.version_id, c.generation_id)
            and documents.safe_version(db, settings, db.get(DocumentVersion, c.version_id))
            else c.state
            if c.state in {"scanning", "processing", "blocked"}
            else "blocked"
        )
        c.revision += 1
        db.flush()
    req.state = "pending" if ready(db, settings, req, doc) else "waiting_ready"
    target = ApprovalTarget(
        request_id=req.id,
        target_kind="document",
        target_id=doc.id,
        review_route=route(db, doc)[0],
        state=req.state,
        basis={},
    )
    db.add(target)
    db.flush()
    if req.action == "restore_version_safety" and route(db, doc)[0] == "personal":
        apply(db, settings, req, doc, op)
        db.add(
            ApprovalDecision(
                request_id=req.id,
                target_id=target.id,
                decision="approve",
                actor_id=context.user_id,
                operation_id=op.id,
                public_content_checked=False,
                basis_revision=req.basis_revision,
                before_scopes=approvals.scopes(db, doc),
                after_scopes=approvals.scopes(db, doc),
            )
        )
        approvals.transition(db, req, target, "applied", op)
    return req


def event(db, req, doc, op, action):
    db.add(
        AuditEvent(
            actor_kind="employee",
            actor_user_id=op.actor_user_id,
            action=action,
            resource_ref="/api/v1/approval-requests/{approval_id}",
            target_id=req.version_id,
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
            event_type=action + ".applied",
            operation_id=op.id,
            payload={
                "document_id": doc.id,
                "version_id": req.version_id,
                "generation_id": req.generation_id,
                "revision": doc.revision,
            },
        )
    )


def apply(db, settings, req, doc, op):
    version = resource(db, DocumentVersion, req.version_id)
    read_verified(db, settings, version)
    if req.action == "activate_version":
        c = resource(db, VersionCandidate, req.candidate_id)
        doc.current_version_id, doc.current_generation_id, doc.title = (
            version.id,
            req.generation_id,
            version.display_title,
        )
        doc.revision += 1
        c.state, c.revision = "activated", c.revision + 1
        event(db, req, doc, op, "document.version_activated")
        if c.origin == "source":
            from app.restart import sources

            identity, row = sources.current_ready(db, doc)
            row.effective_at, identity.last_effective_at = sources.now(), sources.now()
            sources.finish(db, row, "effective")
    else:
        receipt = recovery_receipt(db, settings, version)
        if not receipt or receipt.id != req.scan_receipt_id:
            raise ApiError(409, "SCAN_REQUIRED", "The recovery scan is no longer current.")
        safety = resource(db, VersionSafetyState, version.id)
        safety.state, safety.effective_receipt_id = "passed", receipt.id
        safety.revision += 1
        doc.revision += 1
        event(db, req, doc, op, "document.version_safety_restored")
    db.flush()


def release(db, req, state):
    if req.action == "activate_version" and req.candidate_id:
        c = resource(db, VersionCandidate, req.candidate_id)
        if c.state in intake.BUSY:
            c.state = (
                ("ready" if c.generation_id else "blocked")
                if state == "stale"
                else "rejected"
                if state == "rejected"
                else "withdrawn"
            )
            intake.cancel_tasks(db, c, "CANDIDATE_" + state.upper())
            c.revision += 1


def bind_ready(db, settings, req):
    if req.action != "activate_version":
        return
    c = db.get(VersionCandidate, req.candidate_id, populate_existing=True)
    if (
        c
        and c.state == "ready"
        and req.generation_id is None
        and generation_ready(db, settings, c.version_id, c.generation_id)
    ):
        req.generation_id = c.generation_id
        c.state, c.revision = "pending_review", c.revision + 1
        db.flush()
