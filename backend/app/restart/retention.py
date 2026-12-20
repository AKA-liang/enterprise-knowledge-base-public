"""Visitor security cleanup is separate from permanent business audit retention."""

import argparse
from datetime import UTC, datetime, timedelta
from time import sleep
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart.audit_schemas import CleanupView, RetentionView, SecurityGrantView
from app.restart.commands import begin_command, check_etag, record_result
from app.restart.context import current_context
from app.restart.database import lock_installation
from app.restart.models import (
    AuditEvent,
    SecurityCleanup,
    SecurityEvent,
    SecurityLogViewGrant,
    SecurityRetentionPolicy,
    User,
    now,
)
from app.restart.worker_runtime import guarded_poll


def policy(db):
    return db.get(SecurityRetentionPolicy, 1, populate_existing=True)


def cutoff_for(days, at=None):
    at = at or now()
    try:
        return at - timedelta(days=days)
    except OverflowError:
        return datetime.min.replace(tzinfo=UTC)


def cleanup_view(row):
    return CleanupView.model_validate(row, from_attributes=True)


def policy_view(db):
    current = policy(db)
    latest = db.scalar(
        select(SecurityCleanup)
        .order_by(SecurityCleanup.created_at.desc(), SecurityCleanup.id.desc())
        .limit(1)
    )
    return RetentionView(
        days=current.days,
        revision=current.revision,
        updated_at=current.updated_at,
        last_cleanup=cleanup_view(latest) if latest else None,
    )


def grant_view(db, user_id):
    from app.restart.audit import security_allowed

    user = db.get(User, user_id, populate_existing=True)
    if not user:
        raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
    row = db.get(SecurityLogViewGrant, user_id, populate_existing=True)
    effective = False
    if row and user.status == "active" and user.idp_subject:
        effective = security_allowed(db, current_context(db, user_id, str(uuid4())))
    return SecurityGrantView(
        user_id=user_id,
        enabled=bool(row and row.valid_from and not row.revoked_at),
        effective=effective,
        granted_by=row.granted_by if row else None,
        valid_from=row.valid_from if row else None,
        revoked_at=row.revoked_at if row else None,
        revision=row.revision if row else 0,
    )


def set_grant(db, settings, actor_id, request_id, user_id, payload, key, match):
    from app.restart.audit import require_system

    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        request_id=request_id,
        method="PUT",
        resource=f"/api/v1/admin/security-log-view-grants/{user_id}",
        action="security_view.set",
        payload=payload,
        key=key,
        authorize=lambda: require_system(current_context(db, actor_id, request_id)),
    )
    if replay:
        return op
    view = grant_view(db, user_id)
    check_etag(match, view.revision)
    if payload.enabled:
        user = db.get(User, user_id)
        if user.status != "active" or not user.idp_subject:
            raise ApiError(
                409, "TARGET_NOT_SYSTEM_ADMIN", "The target must be a current system administrator."
            )
        ctx = current_context(db, user_id, request_id)
        if not ctx.has_role("system_admin"):
            raise ApiError(
                409, "TARGET_NOT_SYSTEM_ADMIN", "The target must be a current system administrator."
            )
    row = db.get(SecurityLogViewGrant, user_id)
    if not row:
        row = SecurityLogViewGrant(user_id=user_id, revision=0)
        db.add(row)
    row.revision += 1
    if payload.enabled:
        row.granted_by, row.valid_from, row.revoked_at = actor_id, now(), None
    else:
        row.revoked_at = now()
    op.target_id, op.state, op.phase = user_id, "applied", "view_grant_committed"
    record_result(
        db, op, aggregate_kind="security_view_grant", revision=row.revision, result="applied"
    )
    event = db.scalar(select(AuditEvent).where(AuditEvent.operation_id == op.id))
    event.safe_details = {"enabled": payload.enabled}
    db.commit()
    return op


def queue_cleanup(db):
    current = policy(db)
    job = SecurityCleanup(policy_revision=current.revision, cutoff=cutoff_for(current.days))
    db.add(job)
    db.flush()
    return job


def change_policy(db, settings, actor_id, request_id, payload, key, match):
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        request_id=request_id,
        method="PUT",
        resource="/api/v1/admin/retention-policies/visitor-security",
        action="security_retention.set",
        payload=payload,
        key=key,
    )
    if replay:
        return op
    current = policy(db)
    check_etag(match, current.revision)
    previous = current.days
    current.days, current.revision = payload.days, current.revision + 1
    current.updated_at, current.updated_by = now(), actor_id
    db.flush()
    job = queue_cleanup(db)
    op.target_id, op.state, op.phase = job.id, "applied", "policy_committed_cleanup_queued"
    record_result(db, op, aggregate_kind="security_cleanup", revision=1, result="applied")
    event = db.scalar(select(AuditEvent).where(AuditEvent.operation_id == op.id))
    event.safe_details = {"days_before": previous, "days_after": current.days}
    db.commit()
    return op


def request_cleanup(db, settings, actor_id, request_id, payload, key, identity=None):
    resource = (
        f"/api/v1/admin/security-cleanups/{identity}/retry"
        if identity
        else "/api/v1/admin/retention-policies/visitor-security/cleanup"
    )
    op, replay = begin_command(
        db,
        settings,
        actor_id=actor_id,
        request_id=request_id,
        method="POST",
        resource=resource,
        action="security_cleanup.request",
        payload=payload,
        key=key,
    )
    if replay:
        return op
    row = db.get(SecurityCleanup, identity) if identity else queue_cleanup(db)
    if row is None:
        raise ApiError(404, "RESOURCE_NOT_FOUND", "Resource unavailable.")
    op.target_id, op.state, op.phase = row.id, "applied", "cleanup_requested"
    record_result(
        db, op, aggregate_kind="security_cleanup", revision=max(row.attempt, 1), result="applied"
    )
    db.commit()
    return op


def attempt_cleanup(factory, identity):
    try:
        with factory.begin() as db:
            lock_installation(db)
            from app.restart.control import verify_current

            verify_current(db, db.info["restart_settings"])
            row = db.get(SecurityCleanup, identity, populate_existing=True)
            if row is None or row.state == "complete":
                return
            current = policy(db)
            # Rebind queued/failed work to the current policy. An old, shorter
            # cutoff must never delete records after a concurrent extension.
            row.policy_revision, row.cutoff = current.revision, cutoff_for(current.days)
            deleted = db.execute(
                delete(SecurityEvent).where(SecurityEvent.created_at <= row.cutoff)
            ).rowcount
            row.attempt += 1
            row.deleted_count, row.state = deleted, "complete"
            row.safe_error, row.completed_at = None, now()
            db.add(
                AuditEvent(
                    actor_kind="system",
                    action="security_cleanup.complete",
                    resource_ref="visitor_security",
                    target_id=row.id,
                    request_id=str(uuid4()),
                    result="complete",
                    safe_details={
                        "deleted_count": deleted,
                        "attempt": row.attempt,
                        "policy_revision": current.revision,
                    },
                )
            )
    except SQLAlchemyError:
        # The deletion and completion receipt roll back together. No exception
        # text, IPs or copied records are retained in the durable failure receipt.
        with factory.begin() as db:
            lock_installation(db)
            from app.restart.control import verify_current

            verify_current(db, db.info["restart_settings"])
            row = db.get(SecurityCleanup, identity, populate_existing=True)
            if row is None or row.state == "complete":
                return
            row.attempt += 1
            row.state, row.safe_error = "retry", "SECURITY_CLEANUP_FAILED"
            db.add(
                AuditEvent(
                    actor_kind="system",
                    action="security_cleanup.failed",
                    resource_ref="visitor_security",
                    target_id=row.id,
                    request_id=str(uuid4()),
                    result="failed",
                    safe_error=row.safe_error,
                    safe_details={"attempt": row.attempt, "policy_revision": row.policy_revision},
                )
            )


def run_one(factory):
    with factory.begin() as db:
        lock_installation(db)
        from app.restart.control import verify_current

        verify_current(db, db.info["restart_settings"])
        pending = db.scalar(
            select(SecurityCleanup)
            .where(SecurityCleanup.state.in_(["queued", "retry"]))
            .order_by(SecurityCleanup.created_at)
            .limit(1)
        )
        if pending is None:
            due = db.scalar(
                select(SecurityEvent.id)
                .where(SecurityEvent.created_at <= cutoff_for(policy(db).days))
                .limit(1)
            )
            if due is None:
                return False
            pending = queue_cleanup(db)
        identity = pending.id
    attempt_cleanup(factory, identity)
    return True


def main():
    from app.restart.config import RestartSettings
    from app.restart.database import create_database, sessions, verify_database

    parser = argparse.ArgumentParser(description="Independent visitor security expiry worker.")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    factory = sessions(engine)
    try:
        while True:
            guarded_poll(run_one, factory, once=args.once)
            if args.once:
                break
            sleep(30)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
