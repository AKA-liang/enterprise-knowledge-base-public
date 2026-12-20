from collections.abc import Callable

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.restart.commands import begin_command, check_etag, record_result
from app.restart.config import RestartSettings
from app.restart.database import lock_installation
from app.restart.identity import ExternalIdentity, IdentityUnknown, RestartIdentityProvider
from app.restart.models import (
    CustomerUnit,
    Department,
    Membership,
    Operation,
    RoleAssignment,
    StatusEvent,
    User,
    now,
)
from app.restart.schemas import (
    AccountCreate,
    AccountPatch,
    AccountStatus,
    DepartmentCreate,
    DepartmentPatch,
    DepartmentStatus,
    MembershipSet,
    RoleSet,
    login_key,
)


def resource(db: Session, model, resource_id: str):
    row = db.get(model, resource_id, populate_existing=True)
    if row is None:
        raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
    return row


def _touch_user(user: User) -> None:
    user.revision += 1
    user.access_revision += 1


def local_command(
    db: Session,
    settings: RestartSettings,
    *,
    actor_id: str,
    method: str,
    route: str,
    key: str | None,
    payload: BaseModel,
    action: str,
    request_id: str,
    model,
    target_id: str | None,
    if_match: str | None,
    mutate: Callable,
    authorize: Callable | None = None,
    aggregate_kind: str | None = None,
) -> Operation:
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method=method,
        resource=route,
        key=key,
        payload=payload,
        action=action,
        request_id=request_id,
        authorize=authorize,
    )
    if replay:
        return op
    target = resource(db, model, target_id) if target_id else None
    if target is not None:
        check_etag(if_match, target.revision)
    target = mutate(target)
    db.flush()
    if model is Department and target.status != "active":
        from app.restart.approvals import cancel_targets

        cancel_targets(db, op, department_id=target.id)
    if model is CustomerUnit and target.status != "active":
        from app.restart.approvals import cancel_targets

        cancel_targets(db, op, target_kind="customer_unit", target_id=target.id)
    op.target_id = target.id
    op.state, op.phase = "applied", "committed"
    record_result(
        db,
        op,
        aggregate_kind=aggregate_kind or ("account" if model is User else "department"),
        revision=target.revision,
        result="applied",
    )
    db.commit()
    return op


def _check_parent(db: Session, parent_id: str | None, department_id: str | None) -> None:
    visited = {department_id} if department_id else set()
    while parent_id:
        if parent_id in visited:
            raise ApiError(400, "VALIDATION_ERROR", "A department cannot contain a parent cycle.")
        visited.add(parent_id)
        parent_id = resource(db, Department, parent_id).parent_id


def create_department(db: Session, payload: DepartmentCreate) -> Department:
    parent_id = str(payload.parent_id) if payload.parent_id else None
    _check_parent(db, parent_id, None)
    row = Department(name=payload.name, parent_id=parent_id)
    db.add(row)
    return row


def patch_department(db: Session, row: Department, payload: DepartmentPatch) -> Department:
    if "parent_id" in payload.model_fields_set:
        parent_id = str(payload.parent_id) if payload.parent_id else None
        _check_parent(db, parent_id, row.id)
        row.parent_id = parent_id
    if "name" in payload.model_fields_set:
        row.name = payload.name.strip()
    row.revision += 1
    return row


def department_status(db: Session, row: Department, payload: DepartmentStatus) -> Department:
    row.status = {"deactivate": "inactive", "reactivate": "active", "archive": "archived"}[
        payload.action
    ]
    row.revision += 1
    ids = set(
        db.scalars(
            select(Membership.user_id).where(
                Membership.department_id == row.id,
                Membership.valid_to.is_(None),
            )
        )
    ) | set(
        db.scalars(
            select(RoleAssignment.user_id).where(
                RoleAssignment.scope_id == row.id,
                RoleAssignment.valid_to.is_(None),
            )
        )
    )
    if ids:
        db.execute(
            update(User)
            .where(User.id.in_(ids))
            .values(
                access_revision=User.access_revision + 1,
                revision=User.revision + 1,
            )
        )
    return row


def patch_account(row: User, payload: AccountPatch) -> User:
    for field in payload.model_fields_set:
        setattr(row, field, getattr(payload, field))
    _touch_user(row)
    return row


def _active_department(db: Session, department_id: str) -> None:
    department = resource(db, Department, department_id)
    if department.status != "active":
        raise ApiError(409, "TARGET_INACTIVE", "The department is not active.")


def set_memberships(db: Session, row: User, payload: MembershipSet) -> User:
    if row.account_kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "Only employees have department memberships.")
    desired = {str(item) for item in payload.department_ids}
    if len(desired) != len(payload.department_ids):
        raise ApiError(400, "VALIDATION_ERROR", "Duplicate departments are not allowed.")
    current = {
        m.department_id: m
        for m in db.scalars(
            select(Membership).where(
                Membership.user_id == row.id,
                Membership.valid_to.is_(None),
            )
        )
    }
    for department_id in sorted(desired - current.keys()):
        _active_department(db, department_id)
    for department_id, membership in current.items():
        if department_id not in desired:
            membership.valid_to = now()
    db.flush()
    for department_id in sorted(desired - current.keys()):
        db.add(Membership(user_id=row.id, department_id=department_id))
    _touch_user(row)
    return row


def set_roles(db: Session, row: User, payload: RoleSet) -> User:
    if row.account_kind != "employee":
        raise ApiError(403, "ACTION_FORBIDDEN", "Customer accounts cannot hold employee roles.")
    desired = {
        (r.role, r.scope_kind, str(r.scope_id) if r.scope_id else None) for r in payload.assignments
    }
    if len(desired) != len(payload.assignments):
        raise ApiError(400, "VALIDATION_ERROR", "Duplicate role assignments are not allowed.")
    current = {
        (r.role, r.scope_kind, r.scope_id): r
        for r in db.scalars(
            select(RoleAssignment).where(
                RoleAssignment.user_id == row.id,
                RoleAssignment.valid_to.is_(None),
            )
        )
    }
    for _, kind, scope_id in desired - current.keys():
        if kind == "department":
            _active_department(db, scope_id)
    for identity, assignment in current.items():
        if identity not in desired:
            assignment.valid_to = now()
    db.flush()
    for role, kind, scope_id in desired - current.keys():
        db.add(RoleAssignment(user_id=row.id, role=role, scope_kind=kind, scope_id=scope_id))
    _touch_user(row)
    return row


def _identity_result(
    db: Session,
    op_id: str,
    settings: RestartSettings,
    identity: ExternalIdentity | None = None,
    *,
    failure: ApiError | None = None,
    unknown: bool = False,
) -> Operation:
    marker = lock_installation(db)
    op = resource(db, Operation, op_id)
    if op.state in {"applied", "failed"}:
        return op
    row = resource(db, User, op.target_id)
    if row.identity_operation_id != op.id:
        raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "A newer identity operation exists.")
    creating = op.action in {"account.create", "registration.create"}
    previous_status = row.status
    status_event = None
    if (
        creating
        and identity is not None
        and (
            identity.operation_id != op.id
            or identity.instance_id != settings.instance_id
            or identity.username != row.login_key
            or not identity.enabled
        )
    ):
        identity, unknown = None, True
    if unknown:
        op.state, op.phase, op.safe_error = (
            "pending_reconciliation",
            "identity_result_unknown",
            "IDENTITY_RESULT_UNKNOWN",
        )
    elif failure is not None:
        op.state, op.phase, op.safe_error = "failed", "identity_rejected", failure.code
        row.identity_operation_id = None
        if creating:
            # This is a failed, unbound admission, not an accepted business account.
            db.delete(row)
    else:
        if creating:
            row.idp_subject = identity.subject
            row.status = "active"
        elif op.action == "account.enable" and row.status != "active":
            row.status = "active"
            status_event = StatusEvent(
                user_id=row.id,
                actor_user_id=op.actor_user_id,
                action="enable",
                operation_id=op.id,
            )
            db.add(status_event)
        row.identity_operation_id = None
        _touch_user(row)
        op.state, op.phase, op.safe_error = "applied", "identity_verified", None
    op.revision += 1
    marker.revision += 1
    db.flush()
    if status_event is not None:
        from app.restart.personal_lifecycle import status_changed

        status_changed(db, settings, row, status_event, op)
    record_result(
        db,
        op,
        aggregate_kind="account",
        revision=row.revision,
        result=op.state,
        previous_status=previous_status if not creating else None,
        new_status=row.status,
        status_event_id=status_event.id if status_event else None,
    )
    db.commit()
    return op


def create_account(
    db: Session,
    settings: RestartSettings,
    provider: RestartIdentityProvider,
    *,
    actor_id: str,
    key: str | None,
    payload: AccountCreate,
    request_id: str,
) -> Operation:
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource="/api/v1/admin/accounts",
        key=key,
        payload=payload,
        action="account.create",
        request_id=request_id,
    )
    if replay:
        return op
    normalized = login_key(payload.username)
    if db.scalar(select(User.id).where(User.login_key == normalized)):
        raise ApiError(409, "USERNAME_ALREADY_EXISTS", "The username is already in use.")
    row = User(
        username=payload.username,
        login_key=normalized,
        account_kind=payload.account_kind,
        display_name=payload.display_name or payload.username,
        status="pending_identity",
        email=payload.email,
        phone=payload.phone,
        created_operation_id=op.id,
        identity_operation_id=op.id,
    )
    db.add(row)
    db.flush()
    op.target_id, op.phase = row.id, "identity_create"
    record_result(db, op, aggregate_kind="account", revision=row.revision, result="accepted")
    db.commit()
    try:
        external = provider.create(
            operation_id=op.id,
            username=normalized,
            display_name=row.display_name,
            email=row.email,
            password=payload.temporary_password.get_secret_value(),
        )
    except IdentityUnknown:
        return _identity_result(db, op.id, settings, unknown=True)
    except ApiError as exc:
        _identity_result(db, op.id, settings, failure=exc)
        raise ApiError(
            exc.status_code,
            exc.code,
            exc.message,
            {
                "operation_id": op.id,
                "status_url": f"/api/v1/operations/{op.id}",
            },
        ) from exc
    return _identity_result(db, op.id, settings, external)


def account_status(
    db: Session,
    settings: RestartSettings,
    provider: RestartIdentityProvider,
    *,
    actor_id: str,
    user_id: str,
    key: str | None,
    if_match: str | None,
    payload: AccountStatus,
    request_id: str,
) -> Operation:
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        method="POST",
        resource=f"/api/v1/admin/accounts/{user_id}/status-events",
        key=key,
        payload=payload,
        action=f"account.{payload.action}",
        request_id=request_id,
    )
    if replay:
        return op
    row = resource(db, User, user_id)
    check_etag(if_match, row.revision)
    if not row.idp_subject or row.identity_operation_id:
        raise ApiError(
            409, "IDENTITY_OPERATION_IN_PROGRESS", "Resolve the current identity operation."
        )
    op.target_id, op.phase = row.id, "identity_status"
    row.identity_operation_id = op.id
    previous_status = row.status
    status_event = None
    if payload.action != "enable":
        row.status = "disabled" if payload.action == "disable" else "offboarded"
        if row.status != previous_status:
            status_event = StatusEvent(
                user_id=row.id,
                actor_user_id=actor_id,
                action=payload.action,
                operation_id=op.id,
            )
            db.add(status_event)
    _touch_user(row)
    db.flush()
    if payload.action != "enable":
        from app.restart.approvals import cancel_targets

        cancel_targets(db, op, owner_id=row.id)
        if row.account_kind == "customer":
            cancel_targets(db, op, target_kind="customer_account", target_id=row.id)
    if status_event is not None:
        from app.restart.personal_lifecycle import status_changed

        status_changed(db, settings, row, status_event, op)
    record_result(
        db,
        op,
        aggregate_kind="account",
        revision=row.revision,
        result="accepted",
        previous_status=previous_status,
        new_status=row.status,
        status_event_id=status_event.id if status_event else None,
    )
    db.commit()
    try:
        provider.set_enabled(row.idp_subject, payload.action == "enable")
    except (IdentityUnknown, ApiError):
        return _identity_result(db, op.id, settings, unknown=True)
    return _identity_result(db, op.id, settings)


def reconcile_operation(
    db: Session, settings: RestartSettings, provider: RestartIdentityProvider, op_id: str
) -> Operation:
    from app.restart.control import verify_current

    lock_installation(db)
    verify_current(db, settings)
    op = resource(db, Operation, op_id)
    if op.state in {"applied", "failed"}:
        return op
    row = resource(db, User, op.target_id)
    if row.identity_operation_id != op.id:
        raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "A newer identity operation exists.")
    if op.action in {"account.create", "registration.create"}:
        found = provider.find(row.login_key)
        if found is None:
            return _identity_result(db, op.id, settings, unknown=True)
        return _identity_result(db, op.id, settings, found)
    if op.action not in {"account.disable", "account.enable", "account.offboard"}:
        raise ApiError(400, "VALIDATION_ERROR", "This operation has no identity reconciliation.")
    found = provider.get(row.idp_subject)
    desired = op.action == "account.enable"
    if found is None:
        return _identity_result(db, op.id, settings, unknown=True)
    if found.enabled != desired:
        try:
            provider.set_enabled(row.idp_subject, desired)
        except (IdentityUnknown, ApiError):
            return _identity_result(db, op.id, settings, unknown=True)
    return _identity_result(db, op.id, settings)
