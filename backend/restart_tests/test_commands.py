import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from app.restart import service
from app.restart.commands import consume_projection_event
from app.restart.models import (
    AuditEvent,
    Department,
    Operation,
    OutboxEvent,
    ProjectionOffset,
    User,
)


@pytest.mark.acceptance("API01")
def test_etag_required_stale_conflict_and_replay_uses_same_operation(runtime, create_department):
    department = create_department()
    path = f"/api/v1/admin/departments/{department['id']}"
    detail = runtime.request("GET", path)
    assert detail.headers["ETag"] == '"v1"'
    assert runtime.request("PATCH", path, {"name": "changed"}).status_code == 428
    key = str(uuid4())
    changed = runtime.request("PATCH", path, {"name": "changed"}, key=key, revision=1)
    assert changed.status_code == 200
    repeated = runtime.request("PATCH", path, {"name": "changed"}, key=key, revision=1)
    assert repeated.status_code == 200
    assert repeated.json()["operation_id"] == changed.json()["operation_id"]
    assert repeated.json()["resource"]["revision"] == 2
    assert runtime.request("PATCH", path, {"name": "stale"}, revision=1).status_code == 409
    conflict = runtime.request("PATCH", path, {"name": "different"}, key=key, revision=2)
    assert (
        conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    )


def test_password_participates_in_keyed_fingerprint_but_is_never_stored(runtime):
    key = str(uuid4())
    body = {"username": "secret", "account_kind": "employee", "temporary_password": "private-first"}
    result = runtime.request("POST", "/api/v1/admin/accounts", body, key=key)
    assert result.status_code == 201
    conflict = runtime.request(
        "POST",
        "/api/v1/admin/accounts",
        {
            **body,
            "temporary_password": "private-second",
        },
        key=key,
    )
    assert conflict.status_code == 409
    with runtime.factory() as db:
        saved = json.dumps(
            {
                table.__tablename__: [r.__dict__ for r in db.scalars(select(table))]
                for table in [Operation, AuditEvent, OutboxEvent]
            },
            default=str,
        )
        assert "private-first" not in saved and "private-second" not in saved
    assert runtime.provider.create_count == 1


@pytest.mark.acceptance("API01")
def test_patch_missing_and_explicit_null_are_different_commands(
    runtime, create_account, create_department
):
    account = create_account(email="kept@example.com")
    key = str(uuid4())
    path = f"/api/v1/admin/accounts/{account['id']}"
    renamed = runtime.request(
        "PATCH", path, {"display_name": "renamed"}, key=key, revision=account["revision"]
    )
    assert renamed.status_code == 200 and renamed.json()["resource"]["email"] == "kept@example.com"
    cleared = runtime.request(
        "PATCH",
        path,
        {"display_name": "renamed", "email": None},
        key=key,
        revision=renamed.json()["resource"]["revision"],
    )
    assert cleared.status_code == 409 and cleared.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    parent = create_department("parent")
    child = create_department("child", parent["id"])
    path = f"/api/v1/admin/departments/{child['id']}"
    key = str(uuid4())
    renamed = runtime.request("PATCH", path, {"name": "renamed"}, key=key, revision=1)
    assert renamed.status_code == 200 and renamed.json()["resource"]["parent_id"] == parent["id"]
    cleared = runtime.request(
        "PATCH",
        path,
        {"name": "renamed", "parent_id": None},
        key=key,
        revision=renamed.json()["resource"]["revision"],
    )
    assert cleared.status_code == 409 and cleared.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.acceptance("OPS04")
def test_audit_outbox_and_business_mutation_rollback_together(runtime, monkeypatch):
    original = service.record_result

    def failing(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected-before-commit")

    monkeypatch.setattr(service, "record_result", failing)
    key = str(uuid4())
    result = runtime.request(
        "POST", "/api/v1/admin/departments", {"name": "must-not-exist"}, key=key
    )
    assert result.status_code == 500
    with runtime.factory() as db:
        assert db.scalar(select(Department).where(Department.name == "must-not-exist")) is None
        assert db.scalar(select(Operation).where(Operation.key == key)) is None
        assert not any(
            e.result == "applied" and e.resource_ref.endswith("departments")
            for e in db.scalars(select(AuditEvent))
        )
        assert db.scalar(select(func.count()).select_from(OutboxEvent)) == 1  # bootstrap only
    monkeypatch.setattr(service, "record_result", original)
    assert (
        runtime.request(
            "POST", "/api/v1/admin/departments", {"name": "must-not-exist"}, key=key
        ).status_code
        == 201
    )


@pytest.mark.acceptance("API01")
def test_equivalent_creation_defaults_replay_the_original_operation(runtime):
    body = {
        "username": "defaults",
        "account_kind": "employee",
        "temporary_password": "test-password",
    }
    key = str(uuid4())
    first = runtime.request("POST", "/api/v1/admin/accounts", body, key=key)
    replay = runtime.request(
        "POST",
        "/api/v1/admin/accounts",
        {
            **body,
            "email": None,
            "phone": None,
            "force_password_reset": True,
        },
        key=key,
    )
    assert first.status_code == replay.status_code == 201
    assert first.json()["operation_id"] == replay.json()["operation_id"]
    assert runtime.provider.create_count == 1


@pytest.mark.acceptance("OPS04")
def test_commit_failure_has_no_fake_success_and_can_retry(runtime):
    fired = False

    # Flush removes new objects from session.new; a transaction-level engine hook
    # reliably exercises the commit boundary after all three writes were staged.
    def engine_failure(connection):
        nonlocal fired
        if not fired:
            fired = True
            raise RuntimeError("injected commit failure")

    event.listen(runtime.engine, "commit", engine_failure)
    key = str(uuid4())
    try:
        result = runtime.request(
            "POST", "/api/v1/admin/departments", {"name": "commit-boundary"}, key=key
        )
        assert result.status_code == 500
    finally:
        event.remove(runtime.engine, "commit", engine_failure)
    with runtime.factory() as db:
        assert db.scalar(select(Operation).where(Operation.key == key)) is None
    assert (
        runtime.request(
            "POST", "/api/v1/admin/departments", {"name": "commit-boundary"}, key=key
        ).status_code
        == 201
    )


@pytest.mark.acceptance("OPS04", "API01")
def test_response_loss_after_commit_is_recovered_without_repeating_write(runtime, monkeypatch):
    import app.restart.application as application

    original = application.JSONResponse
    fired = False

    def lose_response(*args, **kwargs):
        nonlocal fired
        content = kwargs.get("content", {})
        if not fired and content.get("state") == "applied":
            fired = True
            raise RuntimeError("response lost after commit")
        return original(*args, **kwargs)

    monkeypatch.setattr(application, "JSONResponse", lose_response)
    key = str(uuid4())
    first = runtime.request("POST", "/api/v1/admin/departments", {"name": "once"}, key=key)
    assert first.status_code == 500
    retry = runtime.request("POST", "/api/v1/admin/departments", {"name": "once"}, key=key)
    assert retry.status_code == 201
    with runtime.factory() as db:
        assert (
            db.scalar(select(func.count()).select_from(Department).where(Department.name == "once"))
            == 1
        )
        op = db.scalar(select(Operation).where(Operation.key == key))
        assert op.id == retry.json()["operation_id"] and op.state == "applied"


@pytest.mark.acceptance("API01")
def test_inflight_same_key_returns_existing_operation_and_never_recreates_identity(runtime):
    entered, release = Event(), Event()
    runtime.provider.before_create = lambda: (entered.set(), release.wait(10))
    body = {
        "username": "inflight",
        "account_kind": "employee",
        "temporary_password": "test-password",
    }
    key = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(runtime.request, "POST", "/api/v1/admin/accounts", body, key=key)
        try:
            assert entered.wait(5)
            second = runtime.request("POST", "/api/v1/admin/accounts", body, key=key)
            assert second.status_code == 202
            assert runtime.provider.create_count == 1
        finally:
            release.set()
        done = first.result(timeout=10)
    assert done.status_code == 201
    assert second.json()["operation_id"] == done.json()["operation_id"]


def test_projection_receipts_rollback_and_old_events_cannot_overwrite(runtime, create_department):
    department = create_department()
    runtime.request(
        "PATCH", f"/api/v1/admin/departments/{department['id']}", {"name": "v2"}, revision=1
    )
    with runtime.factory() as db:
        events = list(
            db.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.aggregate_id == department["id"],
                )
                .order_by(OutboxEvent.aggregate_revision)
            )
        )
        seen = []

        def handler(session, event):
            seen.append(event.aggregate_revision)

        assert consume_projection_event(db, events[1].id, "test-projection", handler) == "applied"
        db.commit()
        assert (
            consume_projection_event(db, events[0].id, "test-projection", handler)
            == "skipped_stale"
        )
        db.commit()
        assert consume_projection_event(db, events[1].id, "test-projection", handler) == "applied"
        db.commit()
        assert seen == [2]
        offset = db.get(ProjectionOffset, ("test-projection", "department", department["id"]))
        assert offset.revision == 2


@pytest.mark.acceptance("API03")
def test_pagination_cursor_binds_actor_query_and_current_revision(runtime, create_department):
    create_department("A")
    create_department("B")
    page = runtime.request("GET", "/api/v1/admin/departments?limit=1").json()
    assert page["has_more"] and page["next_cursor"]
    cursor = page["next_cursor"]
    assert (
        runtime.request("GET", f"/api/v1/admin/departments?limit=1&cursor={cursor}").status_code
        == 200
    )
    changed_query = runtime.request("GET", f"/api/v1/admin/departments?limit=2&cursor={cursor}")
    assert changed_query.status_code == 409
    create_department("C")
    stale = runtime.request("GET", f"/api/v1/admin/departments?limit=1&cursor={cursor}")
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ACCESS_CONTEXT_CHANGED"


@pytest.mark.acceptance("API03")
def test_errors_reject_unknown_fields_without_echoing_secrets_and_keep_request_id(runtime):
    request_id = str(uuid4())
    secret = "do-not-echo-password"
    result = runtime.client.post(
        "/api/v1/admin/accounts",
        headers={
            "X-Dev-Subject": "fixture-admin",
            "X-Request-ID": request_id,
        },
        json={"username": "bad", "temporary_password": secret, "unknown": secret},
    )
    assert result.status_code == 400 and result.headers["X-Request-ID"] == request_id
    assert result.json()["error"]["request_id"] == request_id
    assert secret not in result.text
    assert runtime.request("GET", "/api/v1/admin/accounts?unknown=value").status_code == 400
    with runtime.factory() as db:
        assert secret not in json.dumps(
            [e.__dict__ for e in db.scalars(select(AuditEvent))], default=str
        )


def test_invalid_bearer_never_falls_back_to_dev_identity(runtime):
    result = runtime.client.get(
        "/api/v1/me",
        headers={
            "Authorization": "unparseable",
            "X-Dev-Subject": "fixture-admin",
        },
    )
    assert result.status_code == 401


def test_operation_visibility_does_not_leak_other_users(runtime, create_account):
    employee = create_account()
    with runtime.factory() as db:
        subject = db.get(User, employee["id"]).idp_subject
    operation = runtime.request(
        "POST", "/api/v1/admin/departments", {"name": "admin operation"}
    ).json()
    result = runtime.request("GET", operation["status_url"], subject=subject)
    assert result.status_code == 404
