"""Document action policy. Metadata is distinct from candidate/history/content rights."""

from sqlalchemy import or_, select

from app.core.errors import ApiError
from app.restart.commands import consume_projection_event
from app.restart.context import refresh_context
from app.restart.document_schemas import DocumentScopeView, DocumentView, VersionView
from app.restart.models import (
    CustomerUnit,
    Department,
    Document,
    DocumentGrant,
    DocumentLifecycleEvent,
    DocumentVersion,
    FileObject,
    ProcessingPolicy,
    RedactedDocumentLink,
    ReviewNotice,
    ScanReceipt,
    User,
    VersionCandidate,
    VersionSafetyState,
    now,
)
from app.restart.service import resource


def unavailable():
    raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")


def live_grants(db, document_id, states=("active",)):
    rows = list(
        db.scalars(
            select(DocumentGrant).where(
                DocumentGrant.document_id == document_id, DocumentGrant.state.in_(states)
            )
        )
    )
    result = []
    for row in rows:
        if row.target_kind == "department":
            target = db.get(Department, row.department_id, populate_existing=True)
        elif row.target_kind == "customer_unit":
            target = db.get(CustomerUnit, row.customer_unit_id, populate_existing=True)
        elif row.target_kind == "customer_account":
            target = db.get(User, row.customer_user_id, populate_existing=True)
        else:
            target = None
        if row.target_kind in {"company", "public"} or (target and target.status == "active"):
            result.append(row)
    return result


def governance_route(db, doc):
    scopes = live_grants(db, doc.id)
    if doc.first_shared_at is None and doc.personal_owner_id:
        return "personal", doc.personal_owner_id
    if doc.lifecycle == "unlisted":
        from app.restart.lifecycle_reviews import zero_scope_source_restore

        if zero_scope_source_restore(db, doc):
            return "company", None
        previous = db.scalar(
            select(DocumentLifecycleEvent)
            .where(
                DocumentLifecycleEvent.document_id == doc.id,
                DocumentLifecycleEvent.action == "unlist",
            )
            .order_by(DocumentLifecycleEvent.document_revision.desc())
            .limit(1)
        )
        if previous:
            department = (
                db.get(Department, previous.department_id, populate_existing=True)
                if previous.department_id
                else None
            )
            if (
                previous.review_route == "department"
                and department
                and department.status == "active"
            ):
                return "department", department.id
            return "company", None
        scopes = live_grants(db, doc.id, ("active", "suspended_unlisted"))
    if len(scopes) == 1 and scopes[0].target_kind == "department":
        return "department", scopes[0].department_id
    return "company", None


def governs(db, context, doc):
    if context.kind != "employee":
        return False
    route, scope = governance_route(db, doc)
    if route == "personal":
        return context.user_id == scope
    return (
        context.has_role("company_knowledge_admin")
        if route == "company"
        else context.has_role("department_knowledge_admin", scope)
    )


def responsible_admin(db, context, doc):
    if context.kind != "employee" or (doc.first_shared_at is None and doc.personal_owner_id):
        return False
    return governs(db, context, doc) or any(
        g.target_kind == "department"
        and context.has_role("department_knowledge_admin", g.department_id)
        for g in live_grants(db, doc.id, ("active", "suspended_unlisted"))
    )


def worklist_allowed(db, context, doc):
    if doc.origin_kind in {"oa", "project", "website"}:
        return responsible_admin(db, context, doc)
    return context.kind == "employee" and (
        context.user_id in {doc.original_uploader_id, doc.maintainer_id, doc.personal_owner_id}
        or responsible_admin(db, context, doc)
    )


def maintains(db, context, doc):
    # Automated sources never confer personal ownership beyond a current role.
    return context.user_id == doc.maintainer_id and (
        doc.origin_kind in {"manual", "web_saved"} or responsible_admin(db, context, doc)
    )


def worklist_statement(context):
    predicates = [
        Document.original_uploader_id == context.user_id,
        Document.maintainer_id == context.user_id,
        Document.personal_owner_id == context.user_id,
    ]
    if context.has_role("company_knowledge_admin"):
        predicates.append(
            or_(Document.first_shared_at.is_not(None), Document.personal_owner_id.is_(None))
        )
    scopes = [scope for role, scope in context.roles if role == "department_knowledge_admin"]
    if scopes:
        predicates.append(
            select(DocumentGrant.id)
            .where(
                DocumentGrant.document_id == Document.id,
                DocumentGrant.state.in_(["active", "suspended_unlisted"]),
                DocumentGrant.target_kind == "department",
                DocumentGrant.department_id.in_(scopes),
            )
            .exists()
        )
    return select(Document).where(
        Document.lifecycle.in_(["available", "unlisted"]), or_(*predicates)
    )


def grant_matches(context, grant):
    if grant.target_kind == "public":
        return True
    if context.kind == "employee":
        return grant.target_kind == "company" or (
            grant.target_kind == "department" and grant.department_id in context.department_ids
        )
    if context.kind == "customer":
        return (
            grant.target_kind == "customer_account" and grant.customer_user_id == context.user_id
        ) or (
            grant.target_kind == "customer_unit"
            and grant.customer_unit_id == context.customer_unit_id
        )
    return False


def safe_version(db, settings, version):
    if version is None or version.object_id is None:
        return False
    obj = db.get(FileObject, version.object_id, populate_existing=True)
    state = db.get(VersionSafetyState, version.id, populate_existing=True)
    receipt = (
        db.get(ScanReceipt, state.effective_receipt_id, populate_existing=True)
        if state and state.effective_receipt_id
        else None
    )
    return bool(
        obj
        and obj.admission_state == "accepted"
        and not obj.purged_at
        and obj.storage_ref
        and state
        and state.state == "passed"
        and receipt
        and receipt.result == "passed"
        and not receipt.revoked_at
        and receipt.object_id == obj.id
        and receipt.sha256 == obj.sha256
        and receipt.size == obj.size
        and receipt.policy_revision == settings.scan_policy_revision
        and (
            receipt.evidence_kind == "real"
            or (settings.environment == "test" and receipt.evidence_kind == "test")
        )
    )


def can_current(db, settings, context, doc):
    if doc.lifecycle != "available":
        return False
    version = db.get(DocumentVersion, doc.current_version_id) if doc.current_version_id else None
    if not safe_version(db, settings, version):
        return False
    if context.kind == "employee" and (
        (doc.first_shared_at is None and doc.personal_owner_id == context.user_id)
        or maintains(db, context, doc)
        or responsible_admin(db, context, doc)
    ):
        return True
    return any(grant_matches(context, grant) for grant in live_grants(db, doc.id))


def candidate_allowed(db, context, doc, candidate):
    if doc.origin_kind in {"oa", "project", "website"} and not responsible_admin(db, context, doc):
        return False
    if candidate.state == "activated" and candidate.version_id != doc.current_version_id:
        return history_allowed(db, context, doc)
    return (
        context.kind == "employee"
        and doc.lifecycle not in {"private_isolated", "purging", "purged"}
        and (
            context.user_id in {doc.maintainer_id, candidate.submitted_by}
            or responsible_admin(db, context, doc)
        )
    )


def history_allowed(db, context, doc):
    if doc.origin_kind in {"oa", "project", "website"} and not responsible_admin(db, context, doc):
        return False
    return (
        context.kind == "employee"
        and doc.lifecycle not in {"private_isolated", "purging", "purged"}
        and (context.user_id == doc.original_uploader_id or responsible_admin(db, context, doc))
    )


def require_document(db, settings, context, document_id, action="view"):
    context = refresh_context(db, context)
    doc = resource(db, Document, document_id)
    management = worklist_allowed(db, context, doc)
    if doc.lifecycle in {"private_isolated", "purging", "purged"}:
        unavailable()
    if not management and not can_current(db, settings, context, doc):
        unavailable()
    allowed = {
        "view": True,
        "worklist": management,
        "policy": context.kind == "employee" and governs(db, context, doc),
        "assign": responsible_admin(db, context, doc),
        "history": history_allowed(db, context, doc),
        "redact": context.kind == "employee"
        and (maintains(db, context, doc) or responsible_admin(db, context, doc))
        and can_current(db, settings, context, doc),
        "notices": context.kind == "employee"
        and (maintains(db, context, doc) or responsible_admin(db, context, doc)),
    }
    if not allowed.get(action, False):
        raise ApiError(403, "ACTION_FORBIDDEN", "This document action is not permitted.")
    return doc


def view(db, settings, context, doc):
    doc = require_document(db, settings, context, doc.id)
    management = worklist_allowed(db, context, doc)
    version = db.get(DocumentVersion, doc.current_version_id) if doc.current_version_id else None
    policy = db.get(ProcessingPolicy, doc.id, populate_existing=True)
    allowed_actions = ["view"]
    from app.restart.personal_lifecycle import private_eligible

    if (
        context.kind == "employee"
        and context.user_id == doc.personal_owner_id
        and private_eligible(db, doc)
    ):
        allowed_actions.append("private_purge")
    if context.kind == "employee" and (
        maintains(db, context, doc)
        or responsible_admin(db, context, doc)
        or doc.first_shared_at is None
        and doc.personal_owner_id == context.user_id
    ):
        allowed_actions.append("version_review")
    if (
        context.kind == "employee"
        and doc.lifecycle == "available"
        and version
        and (maintains(db, context, doc) or responsible_admin(db, context, doc))
    ):
        allowed_actions.append("open_scope")
    can_change_scopes = bool(
        context.kind == "employee"
        and doc.first_shared_at
        and version
        and (maintains(db, context, doc) or responsible_admin(db, context, doc))
    )
    scope_states = []
    if can_change_scopes:
        from app.restart.approvals import current_target

        for grant in db.scalars(
            select(DocumentGrant)
            .where(DocumentGrant.document_id == doc.id)
            .order_by(DocumentGrant.id)
        ):
            target_id = grant.department_id or grant.customer_unit_id or grant.customer_user_id
            if (
                context.user_id != doc.maintainer_id
                and not context.has_role("company_knowledge_admin")
                and not (
                    grant.target_kind == "department"
                    and context.has_role("department_knowledge_admin", target_id)
                )
            ):
                continue
            scope_states.append(
                DocumentScopeView(
                    kind=grant.target_kind,
                    id=target_id,
                    state=grant.state,
                    target_active=current_target(db, grant.target_kind, target_id),
                )
            )
        if any(g.state in {"active", "suspended_unlisted"} for g in scope_states):
            allowed_actions.append("revoke_scope")
        if doc.lifecycle == "available" and db.scalar(
            select(DocumentGrant.id)
            .where(
                DocumentGrant.document_id == doc.id,
                DocumentGrant.state.in_(["active", "suspended_unlisted"]),
            )
            .limit(1)
        ):
            allowed_actions.append("unlist")
        if doc.lifecycle == "unlisted" or any(
            g.state == "suspended_unlisted" for g in scope_states
        ):
            allowed_actions.append("restore")
    for name, condition in [
        ("download", version is not None and can_current(db, settings, context, doc)),
        (
            "upload",
            doc.lifecycle == "available"
            and doc.origin_kind in {"manual", "web_saved"}
            and (maintains(db, context, doc) or responsible_admin(db, context, doc)),
        ),
        ("history", history_allowed(db, context, doc)),
        (
            "events",
            doc.lifecycle in {"available", "unlisted"}
            and (
                (
                    doc.origin_kind in {"manual", "web_saved"}
                    and context.user_id == doc.original_uploader_id
                )
                or maintains(db, context, doc)
                or responsible_admin(db, context, doc)
            ),
        ),
        ("policy", governs(db, context, doc)),
        ("assign", responsible_admin(db, context, doc)),
        (
            "redact",
            (maintains(db, context, doc) or responsible_admin(db, context, doc))
            and can_current(db, settings, context, doc),
        ),
        ("notices", maintains(db, context, doc) or responsible_admin(db, context, doc)),
    ]:
        if condition and (context.kind == "employee" or name == "download"):
            allowed_actions.append(name)
    from app.restart.lifecycle_reviews import zero_scope_source_restore

    governance_restore = bool(
        context.has_role("company_knowledge_admin") and zero_scope_source_restore(db, doc)
    )
    if governance_restore and "restore" not in allowed_actions:
        allowed_actions.append("restore")
    restoration_version = None
    if "restore" in allowed_actions and doc.origin_kind in {"oa", "project", "website"}:
        from app.restart.sources import current_ready

        source_identity, source_run = current_ready(db, doc)
        if (
            source_identity
            and source_identity.source_state == "active"
            and source_run
            and source_run.state in {"pending_restore", "pending_review", "effective"}
        ):
            restoration_version = source_run.version_id
        else:
            allowed_actions.remove("restore")
            governance_restore = False
    return DocumentView(
        id=doc.id,
        title=version.display_title if version else None,
        current_version_id=doc.current_version_id,
        lifecycle=doc.lifecycle,
        revision=doc.revision,
        authorization_revision=doc.authorization_revision,
        origin_kind=doc.origin_kind if management else None,
        original_uploader_id=doc.original_uploader_id if management else None,
        maintainer_id=doc.maintainer_id if management else None,
        first_shared_at=doc.first_shared_at if management else None,
        external_processing_forbidden=policy.external_processing_forbidden
        if management and policy
        else None,
        policy_revision=policy.revision if management and policy else None,
        allowed_actions=allowed_actions,
        scope_states=scope_states,
        source_restoration_version_id=restoration_version,
        source_governance_restore=governance_restore,
    )


def versions(db, settings, context, doc):
    doc = require_document(db, settings, context, doc.id)
    full = history_allowed(db, context, doc)
    result = []
    for row in db.scalars(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == doc.id)
        .order_by(DocumentVersion.version_number)
    ):
        candidate = db.scalar(
            select(VersionCandidate)
            .where(VersionCandidate.version_id == row.id)
            .order_by(VersionCandidate.id.desc())
            .limit(1)
        )
        if candidate and candidate.state != "activated":
            include = candidate_allowed(db, context, doc, candidate)
        else:
            include = (
                full
                or (worklist_allowed(db, context, doc) and row.id == doc.current_version_id)
                or (row.id == doc.current_version_id and can_current(db, settings, context, doc))
            )
        if include:
            safety = db.get(VersionSafetyState, row.id)
            from app.restart.version_reviews import recovery_receipt

            receipt = recovery_receipt(db, settings, row)
            result.append(
                VersionView(
                    id=row.id,
                    version_number=row.version_number,
                    display_title=row.display_title,
                    original_filename=row.original_filename,
                    media_type=row.media_type,
                    created_at=row.created_at,
                    safety_state=safety.state if safety else "unknown",
                    effective=row.id == doc.current_version_id,
                    restoration_receipt_id=receipt.id if receipt else None,
                    allowed_actions=["restore_version_safety"]
                    if receipt
                    and context.kind == "employee"
                    and (
                        doc.first_shared_at is not None
                        or not doc.personal_owner_id
                        or doc.personal_owner_id == context.user_id
                    )
                    and (
                        maintains(db, context, doc)
                        or responsible_admin(db, context, doc)
                        or doc.first_shared_at is None
                        and doc.personal_owner_id == context.user_id
                    )
                    else [],
                )
            )
    return result


def assign(db, doc, payload):
    user = resource(db, User, str(payload.new_maintainer_user_id))
    if user.account_kind != "employee" or user.status != "active":
        raise ApiError(409, "TARGET_INACTIVE", "An active employee maintainer is required.")
    doc.maintainer_id = user.id
    doc.revision += 1
    doc.authorization_revision += 1
    from app.restart.personal_lifecycle import handover_assigned

    handover_assigned(db, doc)
    return doc


def set_policy(db, doc, payload, actor_id):
    policy = db.get(ProcessingPolicy, doc.id)
    if policy is None:
        # Missing initial policy is a fail-closed condition for processing, never implied consent.
        policy = ProcessingPolicy(document_id=doc.id, revision=0)
        db.add(policy)
    policy.external_processing_forbidden = payload.external_processing_forbidden
    policy.revision += 1
    policy.changed_by, policy.changed_at = actor_id, now()
    doc.revision += 1
    return doc


def check_processing_policy(
    db, settings, context, document_id, policy_revision, *, restricted_service=False
):
    require_document(db, settings, context, document_id)
    policy = db.get(ProcessingPolicy, document_id, populate_existing=True)
    if policy is None or policy.revision != policy_revision:
        raise ApiError(409, "PROCESSING_POLICY_CHANGED", "Reload the current processing policy.")
    if policy.external_processing_forbidden and not restricted_service:
        raise ApiError(
            403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible processing service is available."
        )


def add_link(db, settings, context, doc, payload):
    target = require_document(db, settings, context, str(payload.redacted_document_id), "notices")
    basis = resource(db, DocumentVersion, str(payload.basis_version_id))
    if basis.document_id != doc.id:
        unavailable()
    if doc.id == target.id:
        raise ApiError(
            400,
            "VALIDATION_ERROR",
            "The redacted document and basis must be independent and valid.",
        )
    if basis.id != doc.current_version_id and not history_allowed(db, context, doc):
        unavailable()
    if not safe_version(db, settings, basis):
        raise ApiError(409, "VERSION_UNAVAILABLE", "The basis version is not safe for use.")
    if db.scalar(
        select(RedactedDocumentLink.id).where(
            RedactedDocumentLink.source_document_id == doc.id,
            RedactedDocumentLink.redacted_document_id == target.id,
        )
    ):
        raise ApiError(409, "LINK_ALREADY_EXISTS", "The document link already exists.")
    db.add(
        RedactedDocumentLink(
            source_document_id=doc.id,
            basis_version_id=basis.id,
            redacted_document_id=target.id,
            created_by=context.user_id,
        )
    )
    doc.revision += 1
    return doc


def consume_review_notice(db, event_id):
    def handle(db, event):
        # Producers in B-08/B-09/B-11 emit these only with the committed effective mutation.
        if event.aggregate_kind != "document" or event.event_type not in {
            "document.version_activated.applied",
            "document.unlisted.applied",
            "document.source_invalidated.applied",
            "document.purged.applied",
        }:
            return
        for link in db.scalars(
            select(RedactedDocumentLink).where(
                RedactedDocumentLink.source_document_id == event.aggregate_id
            )
        ):
            db.add(ReviewNotice(link_id=link.id, event_id=event.id))

    return consume_projection_event(db, event_id, "redacted-review-notices", handle)
