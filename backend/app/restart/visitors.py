"""Database-backed public admission shared by workers; no IP identity tracking."""

import hashlib
import hmac
import secrets
from contextlib import contextmanager
from datetime import timedelta
from threading import Event, Thread

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart.audit import aware
from app.restart.database import lock_installation
from app.restart.models import PublicRateBucket, PublicRequestLease, VisitorSession, now

COOKIE = "rag_restart_visitor"


def token_digest(settings, token: str) -> str:
    return hmac.new(
        settings.command_hmac_secret.get_secret_value().encode(),
        b"visitor\0" + token.encode(),
        hashlib.sha256,
    ).hexdigest()


def find_session(db, settings, token: str | None) -> VisitorSession:
    row = None
    if token and len(token) <= 256:
        row = db.scalar(
            select(VisitorSession).where(
                VisitorSession.token_digest == token_digest(settings, token),
                VisitorSession.expires_at > now(),
            )
        )
    if row is None:
        raise ApiError(401, "VISITOR_SESSION_REQUIRED", "Start a current visitor session.")
    return row


def create_session(db, settings):
    lock_installation(db)
    # Only session identifiers are stored here; conversations have their own retention rules.
    db.execute(delete(PublicRequestLease).where(PublicRequestLease.expires_at <= now()))
    db.execute(
        delete(VisitorSession).where(
            VisitorSession.expires_at <= now(),
            ~select(PublicRequestLease.id)
            .where(PublicRequestLease.session_id == VisitorSession.id)
            .exists(),
        )
    )
    token = secrets.token_urlsafe(48)
    row = VisitorSession(
        token_digest=token_digest(settings, token),
        expires_at=now() + timedelta(seconds=settings.visitor_session_seconds),
    )
    db.add(row)
    db.commit()
    return row, token


@contextmanager
def public_slot(factory, settings, session_id=None, *, download=False):
    with factory.begin() as db:
        lock_installation(db)
        at = now()
        db.execute(delete(PublicRequestLease).where(PublicRequestLease.expires_at <= at))
        db.execute(
            delete(PublicRateBucket).where(
                PublicRateBucket.window_started_at
                < at - timedelta(seconds=settings.public_window_seconds * 2)
            )
        )
        count = db.scalar(select(func.count()).select_from(PublicRequestLease))
        if count >= settings.public_concurrency:
            raise ApiError(429, "PUBLIC_CONCURRENCY_LIMIT", "Public concurrency limit reached.")
        for bucket_key, limit in [
            ("global", settings.public_requests_per_window),
            *(
                [(f"session:{session_id}", settings.public_session_requests_per_window)]
                if session_id
                else []
            ),
        ]:
            row = db.get(PublicRateBucket, bucket_key)
            if row is None:
                row = PublicRateBucket(
                    bucket_key=bucket_key, window_started_at=at, requests=0, downloads=0
                )
                db.add(row)
            elif (
                at - aware(row.window_started_at)
            ).total_seconds() >= settings.public_window_seconds:
                row.window_started_at, row.requests, row.downloads = at, 0, 0
            if row.requests >= limit or (
                download and row.downloads >= settings.public_downloads_per_window
            ):
                raise ApiError(
                    429, "PUBLIC_RATE_LIMIT", "Public request or download limit reached."
                )
            row.requests += 1
            row.downloads += int(download)
        lease = PublicRequestLease(
            session_id=session_id, expires_at=at + timedelta(seconds=settings.public_lease_seconds)
        )
        db.add(lease)
        db.flush()
        lease_id = lease.id
    stopped, failed = Event(), Event()

    def heartbeat():
        while not stopped.wait(settings.public_lease_seconds / 3):
            try:
                with factory.begin() as db:
                    result = db.execute(
                        update(PublicRequestLease)
                        .where(
                            PublicRequestLease.id == lease_id,
                            PublicRequestLease.expires_at > now(),
                        )
                        .values(expires_at=now() + timedelta(seconds=settings.public_lease_seconds))
                    )
                    if result.rowcount != 1:
                        failed.set()
                        return
            except SQLAlchemyError:
                failed.set()
                return

    worker = Thread(target=heartbeat, name="restart-public-lease", daemon=True)
    worker.start()
    try:
        yield
        with factory() as db:
            valid = db.scalar(
                select(PublicRequestLease.id).where(
                    PublicRequestLease.id == lease_id, PublicRequestLease.expires_at > now()
                )
            )
        if failed.is_set() or not valid:
            raise ApiError(
                503, "DEPENDENCY_UNAVAILABLE", "Public admission lease is no longer valid."
            )
    finally:
        stopped.set()
        worker.join(timeout=5)
        with factory.begin() as db:
            db.execute(delete(PublicRequestLease).where(PublicRequestLease.id == lease_id))
