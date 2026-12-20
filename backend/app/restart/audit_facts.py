"""Capture typed references at event creation, never reconstruct past scopes from live grants."""

from sqlalchemy import select

from app.restart.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalTarget,
    AuditEvent,
    ContentGrant,
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    DocumentVersion,
    IntakeAttempt,
    RedactedDocumentLink,
    ScopeChangeItem,
    VersionCandidate,
)


def known(db, model, identity):
    if not identity:
        return None
    return next((r for r in db.new if isinstance(r, model) and r.id == identity), None) or db.get(
        model, identity
    )


def matching(db, model, column, value):
    rows = list(db.scalars(select(model).where(getattr(model, column) == value)))
    return rows + [
        r for r in db.new if isinstance(r, model) and getattr(r, column) == value and r not in rows
    ]


def scope(kind, identity):
    return {"kind": kind, "id": identity}


def grant_scope(row):
    return scope(row.target_kind, row.department_id or row.customer_unit_id or row.customer_user_id)


def subject(db, doc_id, version_id=None, scopes=None, changes=None):
    doc = known(db, Document, doc_id)
    if doc is None:
        return None
    return {
        "document_id": doc.id,
        "version_id": version_id or doc.current_version_id,
        "scopes": scopes
        if scopes is not None
        else [
            grant_scope(g)
            for g in matching(db, DocumentGrant, "document_id", doc.id)
            if g.state in {"active", "suspended_unlisted"}
        ],
        "changes": changes or {},
    }


def approval_subject(db, req, targets):
    scopes = [scope(t.target_kind, t.target_id) for t in targets if t.target_kind != "document"]
    if not scopes:
        # Unified version/unlisting review uses its persisted submission basis.
        scopes = [
            scope(s["kind"], s.get("id")) if isinstance(s, dict) else scope(s[0], s[1] or None)
            for s in req.basis.get("scopes", [])
        ]
    changes = {"approval_action": req.action}
    for target in targets:
        for decision in matching(db, ApprovalDecision, "target_id", target.id):
            changes["before_scopes"] = decision.before_scopes
            changes["after_scopes"] = decision.after_scopes
    return subject(db, req.document_id, req.version_id, scopes, changes)


def legacy_references(db, row):
    # B-02 records survive upgrades. Resolve typed relationships, but never
    # invent their historical version or scope using today's document grants.
    facts = [s for s in references(db, row) if s]
    for fact in facts:
        fact["scopes"], fact["changes"] = [], {}
        fact["version_id"] = None
    return facts


def references(db, row):
    identity, action = row.target_id, row.action
    if not identity:
        return []
    if action.startswith("scope_batch."):
        items = (
            [known(db, ScopeChangeItem, identity)]
            if action.startswith("scope_batch.item.")
            else matching(db, ScopeChangeItem, "batch_id", identity)
        )
        return [
            subject(
                db,
                i.document_id,
                i.version_id,
                [scope(i.target_kind, i.target_id)],
                {"approval_action": i.action},
            )
            for i in items
            if i
        ]
    if action.startswith("approval."):
        target = (
            known(db, ApprovalTarget, identity) if action.startswith("approval.target.") else None
        )
        req = known(db, ApprovalRequest, target.request_id if target else identity)
        if req:
            return [
                approval_subject(
                    db,
                    req,
                    [target] if target else matching(db, ApprovalTarget, "request_id", req.id),
                )
            ]
    if action in {
        "document.version_activated",
        "document.version_safety_restored",
        "file.content_read",
        "file.version_isolated",
        "file.rescan",
    }:
        version = known(db, DocumentVersion, identity)
        return [subject(db, version.document_id, version.id)] if version else []
    if action.startswith("file."):
        if action == "file.content_grant":
            obj = known(db, ContentGrant, identity)
        elif action == "file.upload_read":
            obj = known(db, IntakeAttempt, identity)
        elif action == "file.candidates_read":
            obj = known(db, Document, identity)
            return [subject(db, obj.id)] if obj else []
        else:
            obj = known(db, VersionCandidate, identity)
        return [subject(db, obj.document_id, getattr(obj, "version_id", None))] if obj else []
    if action.startswith("document."):
        doc = known(db, Document, identity)
        if doc:
            changes = {}
            for fact in (
                matching(db, DocumentLifecycleEvent, "operation_id", row.operation_id)
                if row.operation_id
                else []
            ):
                if fact.document_id == doc.id:
                    changes = {
                        "before_scopes": fact.before_scopes,
                        "after_scopes": fact.after_scopes,
                    }
            return [subject(db, doc.id, changes=changes)]
        link = known(db, RedactedDocumentLink, identity)
        if link:
            return [subject(db, link.source_document_id, link.basis_version_id)]
    return []


def capture_facts(db, *_):
    for row in list(db.new):
        if isinstance(row, AuditEvent) and row.caller_ref is None:
            row.caller_ref = db.info.get("agent_caller_ref")
        if not isinstance(row, AuditEvent) or row.category == "audit_access":
            continue
        if row.subjects:
            continue
        row.subjects = [s for s in references(db, row) if s]
        if row.subjects:
            row.category = "document"
        elif row.action.startswith("personal_purge."):
            row.category = "personal_purge"
        elif row.action.startswith("business.") or (row.resource_ref or "").startswith(
            "/api/v1/business/"
        ):
            row.category = "business"
        elif row.action.startswith("source.") or (row.resource_ref or "").startswith(
            ("/api/v1/source-", "/api/v1/internal/source-events")
        ):
            row.category = "sources"
        else:
            row.category = row.category or "operations"
