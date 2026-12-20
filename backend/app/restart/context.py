"""Current qualifications, never claims supplied by a model or cached token."""

from dataclasses import dataclass, replace

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.models import CustomerMembership, CustomerUnit, Installation, VisitorSession, now
from app.restart.security import account_view, current_user


@dataclass(frozen=True)
class PolicyContext:
    kind: str
    user_id: str | None
    visitor_session_id: str | None
    request_id: str
    department_ids: frozenset[str]
    roles: frozenset[tuple[str, str | None]]
    customer_unit_id: str | None
    access_revision: int
    revision: int

    def has_role(self, role: str, scope_id: str | None = None) -> bool:
        return (role, scope_id) in self.roles


def customer_unit(db, user_id: str, *, effective_only=True) -> str | None:
    query = (
        select(CustomerMembership.unit_id)
        .join(CustomerUnit)
        .where(
            CustomerMembership.customer_user_id == user_id,
            CustomerMembership.valid_to.is_(None),
            CustomerMembership.valid_from <= now(),
        )
    )
    if effective_only:
        query = query.where(CustomerUnit.status == "active")
    return db.scalar(query)


def current_context(db, actor_id: str, request_id: str) -> PolicyContext:
    user = current_user(db, actor_id)
    view = account_view(db, user, effective_only=True)
    marker = db.get(Installation, 1, populate_existing=True)
    return PolicyContext(
        user.account_kind,
        user.id,
        None,
        request_id,
        frozenset(str(v) for v in view.department_ids),
        frozenset((r.role, str(r.scope_id) if r.scope_id else None) for r in view.role_assignments),
        customer_unit(db, user.id) if user.account_kind == "customer" else None,
        user.access_revision,
        marker.revision,
    )


def visitor_context(db, session_id: str, request_id: str) -> PolicyContext:
    row = db.scalar(
        select(VisitorSession)
        .where(VisitorSession.id == session_id, VisitorSession.expires_at > now())
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ApiError(401, "VISITOR_SESSION_REQUIRED", "Start a current visitor session.")
    marker = db.get(Installation, 1, populate_existing=True)
    return PolicyContext(
        "visitor", None, row.id, request_id, frozenset(), frozenset(), None, 0, marker.revision
    )


def refresh_context(db, context: PolicyContext) -> PolicyContext:
    return (
        current_context(db, context.user_id, context.request_id)
        if context.user_id
        else visitor_context(db, context.visitor_session_id, context.request_id)
    )


def assert_context(db, context: PolicyContext, *, check_revision: bool = True) -> PolicyContext:
    current = refresh_context(db, context)
    if not check_revision:
        context = replace(context, revision=current.revision)
    if current != context:
        raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "The access context changed; reload.")
    return current


def actions(context: PolicyContext) -> list[str]:
    if context.kind == "visitor":
        return ["public.metadata.read", "knowledge.search", "knowledge.chat"]
    available = ["identity.read", "documents.read", "knowledge.search", "knowledge.chat"]
    available += ["agent.use"]
    available += ["business.read"]
    if context.kind == "employee":
        available += [
            "documents.worklist",
            "files.upload",
            "approvals.read",
            "scope_batches.submit",
            "personal_purge.results",
            "web.search",
            "web.save",
        ]
    if context.kind == "customer":
        available += ["customer.membership.request", "customer.membership.read"]
    if context.has_role("system_admin"):
        available += [
            "identity.admin",
            "customer.admin",
            "audit.operations",
            "security.retention.manage",
            "security.grants.manage",
            "personal_purge.operations",
            "recovery.operations",
        ]
    if context.has_role("company_knowledge_admin") or any(
        r == "department_knowledge_admin" for r, _ in context.roles
    ):
        available += ["audit.governance", "maintenance.handovers"]
    if context.kind == "employee" and context.has_role("company_knowledge_admin"):
        available += ["business.manage", "sources.manage"]
    return available
