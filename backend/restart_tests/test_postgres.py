from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.restart import database
from app.restart.commands import consume_projection_event
from app.restart.database import lock_installation
from app.restart.models import (
    Base,
    ConsumerReceipt,
    Department,
    Operation,
    OutboxEvent,
    RoleAssignment,
    User,
    now,
)


def assert_current_application_tables(engine):
    # PostgreSQL stores business records in their own schema.
    expected = {t.name for t in Base.metadata.tables.values() if t.schema is None}
    assert set(inspect(engine).get_table_names()) == expected | {"alembic_version"}


def parallel(runtime, action):
    barrier = Barrier(2)

    def run(index):
        barrier.wait(timeout=5)
        return action(index)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, range(2)))


@pytest.mark.acceptance("BOOT01", "AUTH01")
def test_native_postgres_migrations_and_unique_login_constraint(postgres_runtime):
    r = postgres_runtime
    assert r.engine.dialect.name == "postgresql"
    columns = inspect(r.engine).get_columns("users")
    assert str(next(c["type"] for c in columns if c["name"] == "id")) == "UUID"
    with r.factory() as db:
        db.add(
            User(
                username="ADMIN",
                login_key="admin",
                account_kind="employee",
                idp_subject="different-subject",
                display_name="duplicate",
                status="active",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


@pytest.mark.acceptance("API01", "OPS04")
def test_postgres_simultaneous_same_key_applies_once(postgres_runtime):
    r = postgres_runtime
    key = str(uuid4())
    results = parallel(
        r, lambda _: r.request("POST", "/api/v1/admin/departments", {"name": "once"}, key=key)
    )
    assert [s.status_code for s in results] == [201, 201]
    assert results[0].json()["operation_id"] == results[1].json()["operation_id"]
    with r.factory() as db:
        assert len(list(db.scalars(select(Department)))) == 1
        assert len(list(db.scalars(select(Operation).where(Operation.key == key)))) == 1


@pytest.mark.acceptance("AUTH01", "I02")
def test_postgres_normalized_username_race_never_calls_provider_twice(postgres_runtime):
    r = postgres_runtime
    results = parallel(
        r,
        lambda i: r.request(
            "POST",
            "/api/v1/admin/accounts",
            {
                "username": ["Ａｌｉｃｅ", " alice "][i],
                "account_kind": "employee",
                "temporary_password": "test-password",
            },
        ),
    )
    assert sorted(s.status_code for s in results) == [201, 409]
    assert r.provider.create_count == 1


@pytest.mark.acceptance("API01")
def test_postgres_competing_etags_have_one_commit(postgres_runtime):
    r = postgres_runtime
    department = r.request("POST", "/api/v1/admin/departments", {"name": "v1"}).json()["resource"]
    path = f"/api/v1/admin/departments/{department['id']}"
    results = parallel(r, lambda i: r.request("PATCH", path, {"name": f"v2-{i}"}, revision=1))
    assert sorted(s.status_code for s in results) == [200, 409]
    assert r.request("GET", path).json()["revision"] == 2


@pytest.mark.acceptance("AUTH03", "API01")
def test_postgres_rechecks_role_after_waiting_for_the_transaction_lock(
    postgres_runtime, monkeypatch
):
    r = postgres_runtime
    user = r.request(
        "POST",
        "/api/v1/admin/accounts",
        {
            "username": "other-admin",
            "account_kind": "employee",
            "temporary_password": "test-password",
        },
    ).json()["resource"]
    r.request(
        "PUT",
        f"/api/v1/admin/accounts/{user['id']}/role-assignments",
        {
            "assignments": [{"role": "system_admin", "scope_kind": "company"}],
        },
        revision=user["revision"],
    )
    with r.factory() as db:
        subject = db.get(User, user["id"]).idp_subject
    entering = Event()
    original = database.lock_installation

    def observe(*args, **kwargs):
        entering.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(database, "lock_installation", observe)
    with r.factory() as blocking, ThreadPoolExecutor(max_workers=1) as pool:
        marker = lock_installation(blocking)
        attempt = pool.submit(
            r.request,
            "POST",
            "/api/v1/admin/departments",
            {"name": "must-not-exist"},
            subject=subject,
        )
        try:
            assert entering.wait(timeout=5)
            role = blocking.scalar(
                select(RoleAssignment).where(
                    RoleAssignment.user_id == user["id"],
                    RoleAssignment.valid_to.is_(None),
                )
            )
            role.valid_to = now()
            marker.revision += 1
            blocking.commit()
        finally:
            blocking.rollback()
        result = attempt.result(timeout=10)
    assert result.status_code == 403
    with r.factory() as db:
        assert db.scalar(select(Department).where(Department.name == "must-not-exist")) is None


def test_postgres_projection_failure_has_no_receipt_until_committed(postgres_runtime):
    r = postgres_runtime
    response = r.request("POST", "/api/v1/admin/departments", {"name": "projection"}).json()
    with r.factory() as db:
        event = db.scalar(
            select(OutboxEvent).where(OutboxEvent.operation_id == response["operation_id"])
        )

        def fail(session, event):
            raise RuntimeError("projection failed")

        with pytest.raises(RuntimeError):
            consume_projection_event(db, event.id, "projection", fail)
        db.rollback()
        assert (
            db.scalar(select(ConsumerReceipt).where(ConsumerReceipt.event_id == event.id)) is None
        )
        assert consume_projection_event(db, event.id, "projection", lambda *_: None) == "applied"
        db.commit()
        assert (
            len(
                list(
                    db.scalars(select(ConsumerReceipt).where(ConsumerReceipt.event_id == event.id))
                )
            )
            == 1
        )
