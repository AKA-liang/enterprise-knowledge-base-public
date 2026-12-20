"""Real local snapshot bytes, independent facts, and fail-closed isolated targets."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from domain_fixtures import subject
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from test_domain_postgres import creator
from test_file_intake import activated
from test_personal_lifecycle import request_purge, status

from app.core.errors import ApiError
from app.restart import file_worker, purge, retention
from app.restart.application import create_app
from app.restart.backups import BackupStore, create_backup, read_backup
from app.restart.control import FactStore, verify_current
from app.restart.database import create_database, sessions
from app.restart.file_store import FileStore, object_reference
from app.restart.models import (
    Document,
    DocumentVersion,
    Installation,
    IsolationPlan,
    PersonalPurge,
    RecoveryRun,
    SecurityCleanup,
    SecurityEvent,
    SecurityLogViewGrant,
    SecurityRetentionPolicy,
    User,
    VersionSafetyState,
    now,
)
from app.restart.recovery import open_recovery, reconcile_current, replay_current, restore_backup

pytestmark = pytest.mark.acceptance("P04", "B01", "B02", "R01", "R02", "INV03", "INV10", "OPS01")


def capture(r):
    with r.factory.begin() as db:
        return create_backup(db, r.settings).id


def target(r, tmp_path, backup_id):
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(f"sqlite+pysqlite:///{tmp_path / 'isolated.db'}"),
            "data_root": tmp_path / "isolated-objects",
            "control_root": r.settings.facts_root.parent,
            "backup_root": r.settings.backups_root.parent,
        }
    )
    run_id = restore_backup(r.settings, settings, backup_id)
    engine = create_database(settings)
    return settings, engine, sessions(engine), run_id


def assert_code(code, callback):
    with pytest.raises(ApiError) as error:
        callback()
    assert error.value.code == code


def test_real_snapshot_replays_purge_before_identity_verified_open(runtime, tmp_path, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    created = activated(r, owner)
    document_id = created["candidate"]["document_id"]
    with r.factory() as db:
        object_id = db.get(
            DocumentVersion, db.get(Document, document_id).current_version_id
        ).object_id
    backup_id = capture(r)
    late_owner = creator(r)("late-owner")
    late_doc_id = activated(r, late_owner, b"late-original")["candidate"]["document_id"]
    late_backup_id = capture(r)
    assert request_purge(r, late_owner, late_doc_id).status_code == 202
    source_response = request_purge(r, owner, document_id)
    assert source_response.status_code == 202
    source_receipt = source_response.json()["purge"]
    settings, engine, factory, identity = target(r, tmp_path, backup_id)
    try:
        assert FileStore(settings).path(object_reference(object_id)).is_file()
        with TestClient(create_app(settings, engine=engine, provider=r.provider)) as client:
            response = client.get("/api/v1/me", headers={"X-Dev-Subject": "fixture-admin"})
            assert response.status_code == 503
        replay_current(factory, settings, identity)
        assert not FileStore(settings).path(object_reference(object_id)).exists()
        with factory() as db:
            assert db.get(Document, document_id).lifecycle == "purged"
            assert all(v.runtime_state == "complete" for v in db.scalars(select(PersonalPurge)))
            assert db.get(Document, late_doc_id).lifecycle == "purged"
            assert db.get(User, late_owner["id"]) is None
            from app.restart.audit import aware

            restored = db.scalar(
                select(PersonalPurge).where(PersonalPurge.document_id == document_id)
            )
            assert aware(restored.effective_at) == aware(
                datetime.fromisoformat(source_receipt["effective_at"])
            )
            assert aware(restored.backup_deadline_at) == aware(
                datetime.fromisoformat(source_receipt["backup_deadline_at"])
            )
            assert db.get(RecoveryRun, identity).state == "ready_to_open"
            assert_code("RESTORE_ISOLATED", lambda: verify_current(db, settings))
            from app.restart.service import reconcile_operation

            assert_code(
                "RESTORE_ISOLATED",
                lambda: reconcile_operation(db, settings, object(), str(uuid4())),
            )
        open_recovery(factory, settings, identity, r.provider)
        with factory() as db:
            verify_current(db, settings)
            due = max(aware(v.backup_deadline_at) for v in db.scalars(select(PersonalPurge)))
        monkeypatch.setattr("app.restart.backups.now", lambda: due + timedelta(seconds=1))
        monkeypatch.setattr("app.restart.purge.now", lambda: due + timedelta(seconds=1))
        for _ in range(2):
            purge.run_one(factory, settings)
        assert not BackupStore(settings).path(backup_id).exists()
        assert not BackupStore(settings).path(late_backup_id).exists()
        # Opening the verified target also blocks the old runtime. Merely
        # acknowledging the new watermark cannot reopen the old database.
        assert r.request("GET", "/api/v1/me").status_code == 503
        reconcile_current(r.factory, r.settings)
        with r.factory() as db:
            assert_code("RESTORE_ISOLATED", lambda: verify_current(db, r.settings))
    finally:
        engine.dispose()


def test_restore_cannot_overwrite_source_or_reuse_nonempty_target(runtime, tmp_path, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    activated(r, owner)
    backup_id = capture(r)
    assert_code(
        "ISOLATED_RESTORE_TARGET_REQUIRED",
        lambda: restore_backup(r.settings, r.settings, backup_id),
    )
    settings, engine, _, _ = target(r, tmp_path, backup_id)
    engine.dispose()

    def no_migration(*_):
        raise AssertionError("A nonempty target must be rejected before initialization.")

    monkeypatch.setattr("app.restart.cli.initialize", no_migration)
    assert_code(
        "ISOLATED_RESTORE_TARGET_REQUIRED", lambda: restore_backup(r.settings, settings, backup_id)
    )


@pytest.mark.parametrize("damage", ["missing", "tampered", "truncated"])
def test_missing_or_incomplete_current_facts_block_http_and_workers(runtime, damage):
    r = runtime
    store = FactStore(r.settings)
    if damage == "missing":
        store.path("head.json").unlink()
    elif damage == "tampered":
        store.path("head.json").write_text('{"instance":"changed"}', encoding="utf-8")
    else:
        store.path("00000000000000000001.json").unlink()
    response = r.request("GET", "/api/v1/me")
    assert (
        response.status_code == 503
        and response.json()["error"]["code"] == "CONTROL_FACTS_UNAVAILABLE"
    )
    assert_code("CONTROL_FACTS_UNAVAILABLE", lambda: file_worker.run_one(r.factory, r.settings))
    assert_code("CONTROL_FACTS_UNAVAILABLE", lambda: purge.run_one(r.factory, r.settings))
    assert_code("CONTROL_FACTS_UNAVAILABLE", lambda: retention.run_one(r.factory))
    from app.restart.service import reconcile_operation

    with r.factory() as db:
        assert_code(
            "CONTROL_FACTS_UNAVAILABLE",
            lambda: reconcile_operation(db, r.settings, object(), str(uuid4())),
        )


def test_durable_purge_intent_survives_database_rollback_and_reconciles(runtime):
    from app.restart.commands import begin_command

    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    key = str(uuid4())
    with r.factory() as db:
        original_revision = db.get(Document, document_id).revision
        op, _ = begin_command(
            db,
            r.settings,
            actor_id=owner["id"],
            method="POST",
            resource=f"/api/v1/documents/{document_id}/private-purge",
            key=key,
            payload={"confirmed": True},
            action="personal_purge.request",
            request_id=str(uuid4()),
            authorize=lambda: None,
        )
        operation_id = op.id
        row = purge.commit_intent(db, r.settings, db.get(Document, document_id), op)
        identity = row.id
        db.rollback()  # Simulate a committed external intent followed by a lost DB commit.
    assert r.request("GET", "/api/v1/me").status_code == 503
    reconcile_current(r.factory, r.settings)
    with r.factory() as db:
        assert db.get(Document, document_id).lifecycle == "purging"
        assert db.get(PersonalPurge, identity)
        verify_current(db, r.settings)
    purge.run_purge(r.factory, r.settings, identity)
    with r.factory() as db:
        assert db.get(Document, document_id).lifecycle == "purged"
    replay = r.request(
        "POST",
        f"/api/v1/documents/{document_id}/private-purge",
        {"confirmed": True},
        key=key,
        revision=original_revision,
        subject=subject(r, owner),
    )
    assert replay.status_code == 202 and replay.json()["operation_id"] == operation_id


def test_unknown_inventory_and_failed_retirement_never_report_complete(runtime, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    backup_id = capture(r)
    result = request_purge(r, owner, document_id).json()["purge"]
    unknown = BackupStore(r.settings).path(str(uuid4()))
    unknown.mkdir()
    purge.run_purge(r.factory, r.settings, result["id"])
    with r.factory() as db:
        row = db.get(PersonalPurge, result["id"])
        assert row.backup_state == "unassessed" and row.completed_at is None
    unknown.rmdir()
    from app.restart.audit import aware

    deadline = now() + timedelta(days=31)
    monkeypatch.setattr("app.restart.backups.now", lambda: deadline)
    monkeypatch.setattr("app.restart.purge.now", lambda: deadline)
    overdue = r.request("GET", f"/api/v1/purge-operations/{result['id']}")
    assert overdue.status_code == 200 and overdue.json()["overdue"]
    monkeypatch.setattr(
        BackupStore, "retire", lambda *_: (_ for _ in ()).throw(OSError("controlled failure"))
    )
    purge.run_purge(r.factory, r.settings, result["id"])
    with r.factory() as db:
        row = db.get(PersonalPurge, result["id"])
        assert row.backup_state == "overdue" and row.completed_at is None
        assert aware(row.backup_deadline_at) < deadline
    assert BackupStore(r.settings).path(backup_id).exists()


def test_late_backup_reappearance_reopens_completion_with_original_deadline(runtime, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    backup_id = capture(r)
    result = request_purge(r, owner, document_id).json()["purge"]
    monkeypatch.setattr("app.restart.backups.now", lambda: now() + timedelta(days=31))
    monkeypatch.setattr("app.restart.purge.now", lambda: now() + timedelta(days=31))
    purge.run_purge(r.factory, r.settings, result["id"])
    with r.factory() as db:
        assert db.get(PersonalPurge, result["id"]).completed_at
    base = BackupStore(r.settings).path(backup_id)
    base.mkdir()
    (base / "late-copy.bin").write_bytes(b"controlled old backup copy")
    monkeypatch.setattr(
        BackupStore, "retire", lambda *_: (_ for _ in ()).throw(OSError("controlled failure"))
    )
    assert purge.run_one(r.factory, r.settings)
    with r.factory() as db:
        row = db.get(PersonalPurge, result["id"])
        assert row.completed_at is None and row.backup_state == "overdue"
        assert row.backup_deadline_at.isoformat()[:19] == result["backup_deadline_at"][:19]
    assert_code("BACKUP_UNAVAILABLE", lambda: read_backup(r.settings, backup_id))


def test_restore_applies_new_stop_event_and_security_cleanup_floor(runtime, tmp_path):
    from app.restart.context import current_context
    from app.restart.models import Membership, ProcessingPolicy, RoleAssignment

    r = runtime
    owner = creator(r)("owner")
    replacement = creator(r)("new-admin")
    department = r.request(
        "POST", "/api/v1/admin/departments", {"name": "controlled scope"}
    ).json()["resource"]
    doc_id = activated(r, owner)["candidate"]["document_id"]
    with r.factory.begin() as db:
        db.add(
            SecurityEvent(
                action="visitor_query",
                resource_ref="fixture",
                result="denied",
                http_status=401,
                request_id=str(uuid4()),
                ip_address="192.0.2.5",
                created_at=now() - timedelta(days=20),
            )
        )
        db.add(
            SecurityEvent(
                action="visitor_query",
                resource_ref="fixture",
                result="denied",
                http_status=401,
                request_id=str(uuid4()),
                ip_address="192.0.2.6",
                created_at=now() - timedelta(days=6, hours=23),
            )
        )
        db.add(
            SecurityLogViewGrant(
                user_id=r.admin_id, granted_by=r.admin_id, valid_from=now(), revision=1
            )
        )
    status(r, owner, "disable")
    r.provider.mode = "unknown_before"
    current_owner = r.request("GET", f"/api/v1/admin/accounts/{owner['id']}").json()
    enabling = r.request(
        "POST",
        f"/api/v1/admin/accounts/{owner['id']}/status-events",
        {"action": "enable"},
        revision=current_owner["revision"],
    )
    assert (
        enabling.status_code in {200, 202} and enabling.json()["state"] == "pending_reconciliation"
    )
    old_enable_id = enabling.json()["operation_id"]
    r.provider.mode = None
    backup_id = capture(r)
    from app.restart.service import reconcile_operation

    with r.factory() as db:
        assert reconcile_operation(db, r.settings, r.provider, old_enable_id).state == "applied"
    status(r, owner, "disable")
    status(r, owner, "offboard")
    with r.factory.begin() as db:
        policy = db.get(SecurityRetentionPolicy, 1)
        processing = db.get(ProcessingPolicy, doc_id)
        if processing is None:
            processing = ProcessingPolicy(document_id=doc_id)
            db.add(processing)
        processing.external_processing_forbidden, processing.changed_by = True, r.admin_id
        db.scalar(
            select(RoleAssignment).where(
                RoleAssignment.user_id == r.admin_id, RoleAssignment.valid_to.is_(None)
            )
        ).valid_to = now()
        db.add(RoleAssignment(user_id=replacement["id"], role="system_admin", scope_kind="company"))
        db.add(Membership(user_id=replacement["id"], department_id=department["id"]))
        policy.days, policy.revision = 7, policy.revision + 1
        db.get(SecurityLogViewGrant, r.admin_id).revoked_at = now()
    assert retention.run_one(r.factory)
    with r.factory.begin() as db:
        assert db.scalar(select(SecurityCleanup)).deleted_count == 1
        policy = db.get(SecurityRetentionPolicy, 1)
        policy.days, policy.revision = 30, policy.revision + 1
        from app.restart.audit import aware

        original_due = aware(
            db.scalar(select(IsolationPlan).where(IsolationPlan.state == "isolated")).due_at
        )
        original_version_time = aware(
            db.get(DocumentVersion, db.get(Document, doc_id).current_version_id).created_at
        )
    settings, engine, factory, identity = target(r, tmp_path, backup_id)
    try:
        replay_current(factory, settings, identity)
        with factory() as db:
            assert db.get(User, owner["id"]).status == "offboarded"
            assert db.get(Document, doc_id).lifecycle == "private_isolated"
            plans = list(db.scalars(select(IsolationPlan)))
            assert len(plans) == 3 and sum(p.state == "isolated" for p in plans) == 1
            assert aware(next(p for p in plans if p.state == "isolated").due_at) == original_due
            assert (
                aware(
                    db.get(DocumentVersion, db.get(Document, doc_id).current_version_id).created_at
                )
                == original_version_time
            )
            assert [v.ip_address for v in db.scalars(select(SecurityEvent))] == ["192.0.2.6"]
            assert db.get(SecurityLogViewGrant, r.admin_id).revoked_at
            assert not current_context(db, r.admin_id, str(uuid4())).has_role("system_admin")
            current = current_context(db, replacement["id"], str(uuid4()))
            assert current.has_role("system_admin") and department["id"] in current.department_ids
            assert db.get(ProcessingPolicy, doc_id).external_processing_forbidden
            assert db.get(User, owner["id"]).identity_operation_id is None
        open_recovery(factory, settings, identity, r.provider)
        with factory() as db:
            # An enable job copied from the old backup is already completed in
            # current facts; it must not enable the subsequently offboarded user.
            assert reconcile_operation(db, settings, object(), old_enable_id).state == "applied"
            assert db.get(User, owner["id"]).status == "offboarded"
    finally:
        engine.dispose()


def test_facts_arriving_during_identity_verification_prevent_open(runtime, tmp_path):
    r = runtime
    owner = creator(r)("owner")
    activated(r, owner)
    settings, engine, factory, identity = target(r, tmp_path, capture(r))
    try:
        replay_current(factory, settings, identity)
        original = r.provider.get
        changed = False

        def current_identity(subject):
            nonlocal changed
            if not changed:
                changed = True
                with r.factory.begin() as db:
                    db.get(User, owner["id"]).access_revision += 1
            return original(subject)

        r.provider.get = current_identity
        assert_code(
            "CONTROL_REPLAY_REQUIRED",
            lambda: open_recovery(factory, settings, identity, r.provider),
        )
        with factory() as db:
            assert db.get(Installation, 1).recovery_state != "open"
        replay_current(factory, settings, identity)
        with r.factory() as pending_source:
            # This transaction started before the verified target opened. Its
            # late authority commit must also respect the activation fence.
            pending_source.get(User, owner["id"]).access_revision += 1
            open_recovery(factory, settings, identity, r.provider)
            assert_code("CONTROL_REPLAY_REQUIRED", pending_source.commit)
            pending_source.rollback()
    finally:
        engine.dispose()


def test_unknown_identity_and_current_infection_hold_restore_closed(runtime, tmp_path):
    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    backup_id = capture(r)
    with r.factory.begin() as db:
        version_id = db.get(Document, document_id).current_version_id
        db.get(VersionSafetyState, version_id).state = "infected"
    settings, engine, factory, identity = target(r, tmp_path, backup_id)
    try:
        replay_current(factory, settings, identity)
        with factory() as db:
            assert db.get(VersionSafetyState, version_id).state == "infected"
        r.provider.users.pop("fixture-admin")
        assert_code(
            "RESTORE_IDENTITY_UNVERIFIED",
            lambda: open_recovery(factory, settings, identity, r.provider),
        )
        with factory() as db:
            assert db.get(Installation, 1).recovery_state != "open"
    finally:
        engine.dispose()


def test_interrupted_backup_is_cataloged_before_any_bytes_and_keeps_deadline(runtime, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    doc_id = activated(r, owner)["candidate"]["document_id"]
    original = FileStore.read

    def interrupted(*_):
        raise OSError("controlled interrupted copy")

    monkeypatch.setattr(FileStore, "read", interrupted)
    with pytest.raises(OSError), r.factory.begin() as db:
        create_backup(db, r.settings)
    monkeypatch.setattr(FileStore, "read", original)
    catalog = BackupStore(r.settings).inventory()
    assert len(catalog) == 1
    backup_id, item = next(iter(catalog.items()))
    assert item["state"] == "creating"
    assert_code("BACKUP_UNAVAILABLE", lambda: read_backup(r.settings, backup_id))
    reconcile_current(r.factory, r.settings)
    response = request_purge(r, owner, doc_id)
    assert (
        response.status_code == 202 and response.json()["purge"]["backup_state"] == "isolated_dirty"
    )


def test_new_purge_arriving_during_replay_is_caught_up_before_ready(runtime, tmp_path, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    settings, engine, factory, identity = target(r, tmp_path, capture(r))
    from app.restart import recovery as implementation

    original = implementation.apply_authority
    calls = 0

    def while_replaying(db, records):
        nonlocal calls
        calls += 1
        original(db, records)
        if calls == 1:
            assert request_purge(r, owner, document_id).status_code == 202

    monkeypatch.setattr(implementation, "apply_authority", while_replaying)
    try:
        replay_current(factory, settings, identity)
        with factory() as db:
            assert calls >= 2 and db.get(Document, document_id).lifecycle == "purged"
            assert (
                db.get(RecoveryRun, identity).verified_sequence
                == FactStore(settings).read()[0]["sequence"]
            )
    finally:
        engine.dispose()


def test_completed_runtime_is_rechecked_and_reappeared_original_is_removed(runtime):
    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    with r.factory() as db:
        object_id = db.get(
            DocumentVersion, db.get(Document, document_id).current_version_id
        ).object_id
    assert request_purge(r, owner, document_id).status_code == 202
    store = FileStore(r.settings)
    store.write(object_reference(object_id), b"controlled late original")
    with r.factory.begin() as db:
        assert_code("PURGE_VERIFICATION_FAILED", lambda: create_backup(db, r.settings))
    assert purge.run_one(r.factory, r.settings)
    assert not store.path(object_reference(object_id)).exists()
    with r.factory() as db:
        assert db.scalar(select(PersonalPurge)).runtime_state == "complete"
