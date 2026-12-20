from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.commands import begin_command, record_result
from app.restart.identity import IdentityUnknown
from app.restart.models import (
    CustomerMembership,
    CustomerMembershipRequest,
    CustomerUnit,
    User,
    now,
)
from app.restart.security import current_user, require_admin
from app.restart.service import _identity_result, _touch_user, resource


def require_customer(db, actor_id):
    user = current_user(db, actor_id)
    if user.account_kind != "customer":
        raise ApiError(403, "ACTION_FORBIDDEN", "A customer account is required.")
    return user


def require_request(db, actor_id, request_id, *, admin=False):
    if admin:
        require_admin(db, actor_id)
    else:
        require_customer(db, actor_id)
    row = resource(db, CustomerMembershipRequest, request_id)
    if not admin and row.customer_user_id != actor_id:
        raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
    return row


def create_unit(db, payload):
    row = CustomerUnit(name=payload.name)
    db.add(row)
    return row


def patch_unit(db, row, payload):
    for name in payload.model_fields_set:
        setattr(row, name, getattr(payload, name))
    row.revision += 1
    for user in db.scalars(
        select(User)
        .join(CustomerMembership, CustomerMembership.customer_user_id == User.id)
        .where(CustomerMembership.unit_id == row.id, CustomerMembership.valid_to.is_(None))
    ):
        _touch_user(user)
    return row


def create_request(db, customer_id, payload):
    require_customer(db, customer_id)
    if payload.unit_id:
        unit = resource(db, CustomerUnit, str(payload.unit_id))
        if unit.status != "active":
            raise ApiError(409, "TARGET_INACTIVE", "The target unit is not active.")
    row = CustomerMembershipRequest(
        customer_user_id=customer_id,
        requested_unit_id=str(payload.unit_id) if payload.unit_id else None,
        requested_unit_name=payload.proposed_unit_name,
    )
    db.add(row)
    return row


def decide_request(db, row, payload, actor_id):
    require_admin(db, actor_id)
    if row.state != "pending":
        raise ApiError(409, "REQUEST_NOT_PENDING", "The membership request is no longer pending.")
    user = require_customer(db, row.customer_user_id)
    row.state = "approved" if payload.decision == "approve" else "rejected"
    row.decision_actor, row.decided_at = actor_id, now()
    row.revision += 1
    if payload.decision == "reject":
        return row
    unit_id = str(payload.matched_unit_id) if payload.matched_unit_id else row.requested_unit_id
    if unit_id:
        unit = resource(db, CustomerUnit, unit_id)
        if unit.status != "active":
            raise ApiError(409, "TARGET_INACTIVE", "The matched unit is not active.")
    else:
        unit = CustomerUnit(name=row.requested_unit_name)
        db.add(unit)
        db.flush()
    previous = db.scalar(
        select(CustomerMembership).where(
            CustomerMembership.customer_user_id == user.id, CustomerMembership.valid_to.is_(None)
        )
    )
    changed = previous is None or previous.unit_id != unit.id
    if changed:
        if previous:
            previous.valid_to = row.decided_at
            db.flush()
        db.add(
            CustomerMembership(
                customer_user_id=user.id,
                unit_id=unit.id,
                approved_request_id=row.id,
                valid_from=row.decided_at,
            )
        )
        _touch_user(user)
        for pending in db.scalars(
            select(CustomerMembershipRequest).where(
                CustomerMembershipRequest.customer_user_id == user.id,
                CustomerMembershipRequest.state == "pending",
                CustomerMembershipRequest.id != row.id,
            )
        ):
            pending.state, pending.safe_reason = "invalidated", "CUSTOMER_MEMBERSHIP_CHANGED"
            pending.revision += 1
    return row


def withdraw_request(row):
    if row.state != "pending":
        raise ApiError(409, "REQUEST_NOT_PENDING", "The membership request is no longer pending.")
    row.state, row.revision = "withdrawn", row.revision + 1
    return row


def register(db, settings, provider, context, payload, key, request_id):
    from app.restart.context import refresh_context

    op, replay = begin_command(
        db,
        settings,
        actor_id=None,
        actor_key=f"visitor:{context.visitor_session_id}",
        authorize=lambda: refresh_context(db, context),
        method="POST",
        resource="/api/v1/customer-registrations",
        key=key,
        payload=payload,
        action="registration.create",
        request_id=request_id,
    )
    if replay:
        return op
    if db.scalar(select(User.id).where(User.login_key == payload.username)):
        raise ApiError(409, "USERNAME_ALREADY_EXISTS", "The username is already in use.")
    row = User(
        username=payload.username,
        login_key=payload.username,
        account_kind="customer",
        display_name=payload.display_name or payload.username,
        email=payload.email,
        phone=payload.phone,
        status="pending_identity",
        created_operation_id=op.id,
        identity_operation_id=op.id,
    )
    db.add(row)
    db.flush()
    op.target_id, op.phase = row.id, "identity_create"
    record_result(db, op, aggregate_kind="account", revision=row.revision, result="accepted")
    db.commit()
    try:
        identity = provider.create(
            operation_id=op.id,
            username=row.login_key,
            display_name=row.display_name,
            email=row.email,
            password=payload.password.get_secret_value(),
            temporary=False,
        )
    except IdentityUnknown:
        return _identity_result(db, op.id, settings, unknown=True)
    except ApiError as exc:
        _identity_result(db, op.id, settings, failure=exc)
        raise ApiError(
            exc.status_code,
            exc.code,
            exc.message,
            {"operation_id": op.id, "status_url": f"/api/v1/customer-registrations/{op.id}"},
        ) from exc
    return _identity_result(db, op.id, settings, identity)
