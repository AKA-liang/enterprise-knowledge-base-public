from functools import lru_cache

import jwt
from jwt import PyJWKClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.restart.config import RestartSettings
from app.restart.models import (
    CustomerMembership,
    CustomerUnit,
    Department,
    Membership,
    RoleAssignment,
    User,
    now,
)
from app.restart.schemas import AccountView, RoleView


@lru_cache
def jwks(url: str) -> PyJWKClient:
    return PyJWKClient(url, cache_jwk_set=True, lifespan=300)


def verify_token_claims(token: str, settings: RestartSettings) -> dict:
    try:
        key = jwks(settings.oidc_jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=settings.oidc_audience,
            issuer=settings.oidc_issuer,
            options={"require": ["exp", "iat", "sub", "iss"]},
        )
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise jwt.InvalidTokenError
        return claims
    except jwt.PyJWKClientConnectionError as exc:
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Identity verification unavailable.") from exc
    except jwt.PyJWTError as exc:
        raise ApiError(401, "AUTHENTICATION_REQUIRED", "A valid login is required.") from exc


def verify_token(token: str, settings: RestartSettings) -> str:
    return verify_token_claims(token, settings)["sub"]


def current_user(db: Session, user_id: str) -> User:
    user = db.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is None or user.status != "active" or not user.idp_subject:
        raise ApiError(401, "AUTHENTICATION_REQUIRED", "An active account is required.")
    return user


def effective_roles(db: Session, user_id: str) -> list[RoleAssignment]:
    return list(
        db.scalars(
            select(RoleAssignment)
            .outerjoin(
                Department,
                RoleAssignment.scope_id == Department.id,
            )
            .where(
                RoleAssignment.user_id == user_id,
                RoleAssignment.valid_to.is_(None),
                RoleAssignment.valid_from <= now(),
                (RoleAssignment.scope_kind == "company") | (Department.status == "active"),
            )
            .order_by(RoleAssignment.role, RoleAssignment.scope_id)
        )
    )


def is_system_admin(db: Session, user: User) -> bool:
    return user.account_kind == "employee" and any(
        role.role == "system_admin" for role in effective_roles(db, user.id)
    )


def require_admin(db: Session, user_id: str) -> User:
    user = current_user(db, user_id)
    if not is_system_admin(db, user):
        raise ApiError(403, "ACTION_FORBIDDEN", "System administration is required.")
    return user


def account_view(db: Session, user: User, *, effective_only: bool = False) -> AccountView:
    membership_query = (
        select(Membership.department_id)
        .join(
            Department,
            Membership.department_id == Department.id,
        )
        .where(Membership.user_id == user.id, Membership.valid_to.is_(None))
    )
    if effective_only:
        membership_query = membership_query.where(
            Membership.valid_from <= now(),
            Department.status == "active",
        )
    departments = list(db.scalars(membership_query.order_by(Membership.department_id)))
    roles = (
        effective_roles(db, user.id)
        if effective_only
        else list(
            db.scalars(
                select(RoleAssignment)
                .where(RoleAssignment.user_id == user.id, RoleAssignment.valid_to.is_(None))
                .order_by(RoleAssignment.role, RoleAssignment.scope_id)
            )
        )
    )
    return AccountView(
        id=user.id,
        username=user.username,
        account_kind=user.account_kind,
        display_name=user.display_name,
        status=user.status,
        email=user.email,
        phone=user.phone,
        department_ids=departments,
        role_assignments=[
            RoleView(
                role=r.role,
                scope_kind=r.scope_kind,
                scope_id=r.scope_id,
            )
            for r in roles
        ],
        access_revision=user.access_revision,
        revision=user.revision,
        identity_operation_id=user.identity_operation_id,
        customer_unit_id=db.scalar(
            select(CustomerMembership.unit_id)
            .join(CustomerUnit)
            .where(
                CustomerMembership.customer_user_id == user.id,
                CustomerMembership.valid_to.is_(None),
                *(
                    [CustomerUnit.status == "active", CustomerMembership.valid_from <= now()]
                    if effective_only
                    else []
                ),
            )
        )
        if user.account_kind == "customer"
        else None,
    )
