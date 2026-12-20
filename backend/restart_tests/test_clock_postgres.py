"""Expiry is an instant, independent of PostgreSQL connection presentation timezone."""

from contextlib import contextmanager
from datetime import timedelta

import pytest
from domain_fixtures import subject
from sqlalchemy import event, select, text
from test_domain_postgres import creator
from test_file_intake import activated, begin_upload, candidate, grant, send_parts

from app.core.errors import ApiError
from app.restart.file_worker import claim, current_job
from app.restart.models import ContentGrant, FileTask, PublicRateBucket, now
from app.restart.visitors import public_slot

pytestmark = pytest.mark.acceptance("API01", "INV01", "SC06", "AUTH06")


@contextmanager
def session_timezone(engine, zone):
    def set_zone(connection, _record, _proxy):
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('TimeZone', %s, false)", (zone,))
        connection.commit()

    event.listen(engine, "checkout", set_zone)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SHOW TimeZone")) == zone
        yield
    finally:
        event.remove(engine, "checkout", set_zone)


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "America/New_York"])
@pytest.mark.parametrize("expired", [False, True])
def test_native_content_grant_expiry(postgres_runtime, zone, expired):
    r = postgres_runtime
    owner = creator(r)()
    original = activated(r, owner)
    issued = grant(r, owner, candidate(r, owner, original)).json()
    with r.factory.begin() as db:
        row = db.get(ContentGrant, issued["grant_id"])
        row.expires_at = now() + timedelta(seconds=-1 if expired else 300)
    with session_timezone(r.engine, zone):
        response = r.request("GET", issued["content_url"], subject=subject(r, owner))
        assert response.status_code == (404 if expired else 200), response.text
        if not expired:
            assert response.content == b"original-body"


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "America/New_York"])
@pytest.mark.parametrize("expired", [False, True])
def test_native_worker_lease_expiry(postgres_runtime, zone, expired):
    r = postgres_runtime
    owner = creator(r)()
    send_parts(r, owner, begin_upload(r, owner))
    identity = claim(r.factory, r.settings)
    assert identity is not None
    with r.factory.begin() as db:
        db.get(FileTask, identity[0]).lease_until = now() + timedelta(
            seconds=-1 if expired else 300
        )
    with session_timezone(r.engine, zone), r.factory() as db:
        assert (current_job(db, identity) is None) == expired


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "America/New_York"])
@pytest.mark.parametrize("expired", [False, True])
def test_native_public_rate_window(postgres_runtime, zone, expired):
    r = postgres_runtime
    r.settings.public_requests_per_window = 1
    with r.factory.begin() as db:
        db.add(
            PublicRateBucket(
                bucket_key="global",
                window_started_at=now()
                - timedelta(seconds=r.settings.public_window_seconds + 1 if expired else 1),
                requests=1,
                downloads=0,
            )
        )
    with session_timezone(r.engine, zone):
        if expired:
            with public_slot(r.factory, r.settings):
                pass
        else:
            with pytest.raises(ApiError) as caught, public_slot(r.factory, r.settings):
                pytest.fail("An unexpired window must retain its limit.")
            assert caught.value.code == "PUBLIC_RATE_LIMIT"
        with r.factory() as db:
            assert db.scalar(select(PublicRateBucket)).requests == 1
