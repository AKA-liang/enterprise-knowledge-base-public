"""B-13: one empty-start flow, real local bytes, explicit controlled component boundaries."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from conftest import capture_http
from domain_fixtures import subject
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from test_approvals import decide, read, scope, setup, submit
from test_document_permissions import company_admin
from test_domain_postgres import creator
from test_file_intake import (
    ControlledScanner,
    activated,
    begin_upload,
    candidate,
    grant,
    retry,
    send_parts,
)
from test_lifecycle_reviews import action, approve, current
from test_personal_lifecycle import request_purge, status
from test_personal_recovery import capture
from test_version_reviews import activation, upload_next

from app.core.errors import ApiError
from app.restart import file_worker, purge
from app.restart.application import create_app
from app.restart.audit import aware
from app.restart.backups import BackupStore
from app.restart.database import create_database, sessions
from app.restart.file_adapters import ControlledProcessor, UnavailableProcessor
from app.restart.file_store import FileStore, object_reference
from app.restart.models import (
    Document,
    DocumentVersion,
    IsolationPlan,
    MaintenanceHandover,
    PersonalPurge,
    VersionCandidate,
)
from app.restart.recovery import open_recovery, replay_current, restore_backup

pytestmark = pytest.mark.acceptance(
    "BOOT01",
    "API01",
    "API02",
    "INV01",
    "INV03",
    "INV04",
    "INV05",
    "INV10",
    "WF01",
    "WF02",
    "WF04",
    "WF07",
    "WF09",
    "SC02",
    "LIFE01",
    "LIFE02",
    "LIFE03",
    "P01",
    "P04",
    "B01",
    "B02",
    "R01",
    "R02",
)


@contextmanager
def isolated_target(r, tmp_path, backup_id):
    schema = None
    if r.engine.dialect.name == "postgresql":
        schema = "restart_stage_restore_" + uuid4().hex
        with r.engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        url = r.engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
        database_url = url.render_as_string(hide_password=False)
    else:
        database_url = f"sqlite+pysqlite:///{tmp_path / 'stage-restored.db'}"
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(database_url),
            "data_root": tmp_path / "stage-restored-objects",
            "control_root": r.settings.facts_root.parent,
            "backup_root": r.settings.backups_root.parent,
        }
    )
    engine = create_database(settings)
    try:
        identity = restore_backup(r.settings, settings, backup_id)
        yield settings, engine, sessions(engine), identity
    finally:
        engine.dispose()
        if schema:
            with r.engine.begin() as connection:
                connection.execute(
                    text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE')
                )
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def stage_flow(r, tmp_path, monkeypatch):
    r.stage_evidence = []
    previous_http = 0

    def step(name, **facts):
        nonlocal previous_http
        r.stage_evidence.append(
            {
                "step": name,
                "database": r.engine.dialect.name,
                "storage": "real managed local file bytes",
                "identity": "controlled FakeIdentityProvider; no real login",
                "scan_processing": "controlled test adapters; no engine/parser acceptance",
                "http_evidence_indexes": [previous_http, len(r.http_evidence)],
                "facts": facts,
            }
        )
        previous_http = len(r.http_evidence)

    assert r.empty_start["tables_before"] == []
    assert not any(r.empty_start["before_bootstrap_counts"].values())
    owner, da, db_admin, a, b = setup(r)
    kc = company_admin(r, creator(r)("company-reviewer"))
    customer = creator(r)("customer", "customer")
    readers = []
    for number, department in enumerate([a, b]):
        reader = creator(r)(f"reader-{number}")
        response = r.request(
            "PUT",
            f"/api/v1/admin/accounts/{reader['id']}/department-memberships",
            {"department_ids": [department["id"]]},
            revision=reader["revision"],
        )
        assert response.status_code == 200, response.text
        readers.append(reader)
    assert r.request("GET", "/health/live").json()["stage"] == "B-00-E"
    assert r.request("GET", "/api/v1/admin/accounts").status_code == 200
    step("empty_database_to_identity", users_created=8, legacy_import=False)

    made = send_parts(r, owner, begin_upload(r, owner))
    assert (
        r.request(
            "GET", f"/api/v1/uploads/{made['upload']['id']}", subject=subject(r, owner)
        ).status_code
        == 200
    )
    assert file_worker.run_one(r.factory, r.settings)
    assert candidate(r, owner, made)["safe_error"] == "SCAN_UNAVAILABLE"
    retry(r, owner, made, "scan")
    assert file_worker.run_one(r.factory, r.settings, scanner=ControlledScanner())
    assert file_worker.run_one(r.factory, r.settings, processor=UnavailableProcessor())
    assert candidate(r, owner, made)["safe_error"] == "PROCESSOR_NOT_CONFIGURED"
    retry(r, owner, made, "processing")
    assert file_worker.run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
    first = candidate(r, owner, made)
    doc = {"id": first["document_id"], "version_id": first["version_id"]}
    assert first["state"] == "activated"
    assert (
        r.request(
            "GET", f"/api/v1/documents/{doc['id']}/candidates", subject=subject(r, owner)
        ).status_code
        == 200
    )
    step(
        "intake_scan_and_processing",
        scan_unavailable="blocked",
        processor_unconfigured="blocked",
        retry="activated",
        candidate_id=first["id"],
    )

    req = submit(
        r,
        owner,
        doc,
        [
            scope("department", a["id"]),
            scope("department", b["id"]),
        ],
    )
    approve(r, da, req, kind="department", target_id=a["id"])
    assert grant(r, readers[0], first).status_code == 201
    assert grant(r, readers[1], first).status_code == 404
    assert grant(r, customer, first).status_code == 404
    approve(r, db_admin, req, kind="department", target_id=b["id"])
    customer_request = submit(r, owner, doc, [scope("customer_account", customer["id"])])
    approve(r, kc, customer_request)
    old_links = [grant(r, reader, first).json()["content_url"] for reader in readers]
    assert read(r, owner, req)["state"] == "applied"
    step("multi_scope_independent_review", request_id=req["id"], independent_targets=3)

    _, new = upload_next(r, owner, doc, data=b"stage second original")
    assert all(grant(r, reader, new).status_code == 404 for reader in readers)
    assert all(
        r.request("GET", url, subject=subject(r, reader)).content == b"original-body"
        for reader, url in zip(readers, old_links, strict=True)
    )
    activation_request = activation(r, owner, doc, new)
    assert decide(r, da, activation_request).status_code == 403
    approve(r, kc, activation_request)
    doc["version_id"] = new["version_id"]
    assert current(r, owner, doc)["current_version_id"] == new["version_id"]
    assert all(
        r.request("GET", url, subject=subject(r, reader)).status_code == 404
        for reader, url in zip(readers, old_links, strict=True)
    )
    links = [grant(r, reader, new).json()["content_url"] for reader in readers]
    assert all(
        r.request("GET", url, subject=subject(r, reader)).content == b"stage second original"
        for reader, url in zip(readers, links, strict=True)
    )
    step(
        "unified_manual_version_activation",
        prior_version=first["version_id"],
        current_version=new["version_id"],
        old_grants_denied=True,
    )

    approve(
        r, kc, action(r, owner, doc, "revoke_scope", [scope("customer_account", customer["id"])])
    )
    assert grant(r, customer, new).status_code == 404
    approve(r, kc, action(r, owner, doc, "unlist"))
    assert all(
        r.request("GET", url, subject=subject(r, reader)).status_code == 404
        for reader, url in zip(readers, links, strict=True)
    )
    restore = action(
        r, owner, doc, "restore", [scope("department", a["id"]), scope("department", b["id"])]
    )
    approve(r, kc, restore, kind="department", target_id=a["id"])
    assert read(r, owner, restore)["state"] == "partial"
    assert [
        r.request("GET", url, subject=subject(r, reader)).status_code
        for reader, url in zip(readers, links, strict=True)
    ] == [200, 404]
    denied = action(
        r, owner, doc, "restore", [scope("customer_account", customer["id"])], expected=409
    )
    assert denied.json()["error"]["code"] == "SCOPE_NOT_SUSPENDED"
    assert request_purge(r, owner, doc["id"]).json()["error"]["code"] == "PRIVATE_PURGE_INELIGIBLE"
    step(
        "revoke_unlist_partial_restore",
        restored_targets=1,
        suspended_targets=1,
        revoked_target_still_denied=True,
        ever_shared_purge_denied=True,
    )
    # Finish the remaining existing target before exercising cross-department handover.
    approve(r, kc, restore, kind="department", target_id=b["id"])

    personal = candidate(r, owner, activated(r, owner, b"stage private original"))
    with r.factory() as session:
        private_object_id = session.get(DocumentVersion, personal["version_id"]).object_id
    late = send_parts(r, owner, begin_upload(r, owner, b"late scan bytes"), b"late scan bytes")
    assert file_worker.run_one(
        r.factory,
        r.settings,
        scanner=ControlledScanner(callback=lambda: status(r, owner, "disable")),
    )
    assert r.request("GET", "/api/v1/me", subject=subject(r, owner)).status_code == 401
    with r.factory() as session:
        assert session.get(Document, personal["document_id"]).lifecycle == "private_isolated"
        assert session.get(Document, doc["id"]).lifecycle == "available"
        assert session.get(VersionCandidate, late["candidate"]["id"]).version_id is None
        plans = list(session.scalars(select(IsolationPlan)))
        assert len(plans) == 2
        assert all(aware(p.due_at) - aware(p.effective_at) == timedelta(days=90) for p in plans)
    assert r.request("GET", f"/api/v1/documents/{personal['document_id']}").status_code == 404
    assert (
        r.request(
            "GET", f"/api/v1/documents/{doc['id']}/maintenance-candidates", subject=subject(r, kc)
        ).status_code
        == 200
    )
    handover = r.request(
        "POST",
        f"/api/v1/documents/{doc['id']}/maintenance-assignments",
        {"new_maintainer_user_id": readers[0]["id"]},
        revision=current(r, kc, doc)["revision"],
        subject=subject(r, kc),
    )
    assert handover.status_code == 200, handover.text
    with r.factory() as session:
        assert session.scalar(select(MaintenanceHandover)).state == "assigned"
        assert session.get(Document, doc["id"]).original_uploader_id == owner["id"]
    status(r, owner, "enable")
    assert current(r, owner, {"id": personal["document_id"]})["lifecycle"] == "available"
    assert current(r, kc, doc)["maintainer_id"] == readers[0]["id"]
    assert not file_worker.run_one(r.factory, r.settings)
    step(
        "disable_isolation_handover_and_late_scan",
        private_isolation_days=90,
        shared_retained=True,
        late_scan_accepted=False,
        timely_enable_restored_private=True,
    )

    backup_id = capture(r)
    assert r.request("GET", "/api/v1/admin/managed-backups").status_code == 200
    purged = request_purge(r, owner, personal["document_id"])
    assert purged.status_code == 202, purged.text
    receipt = purged.json()["purge"]
    assert receipt["runtime_state"] == "complete" and not receipt["complete"]
    assert (
        r.request("POST", f"/api/v1/purge-operations/{receipt['id']}/retry", {}).status_code == 202
    )
    with r.factory() as session:
        assert session.get(Document, personal["document_id"]).lifecycle == "purged"
        assert session.get(Document, doc["id"]).current_version_id == new["version_id"]
    step(
        "private_purge_with_separate_backup_receipt",
        runtime="complete",
        backup="isolated_dirty",
        purge_id=receipt["id"],
        original_deadline=receipt["backup_deadline_at"],
    )

    with isolated_target(r, tmp_path, backup_id) as (settings, engine, factory, identity):
        assert FileStore(settings).path(object_reference(private_object_id)).is_file()
        app = create_app(settings, engine=engine, provider=r.provider)
        with TestClient(app) as client:
            restored_http = capture_http(client)
            headers = {"X-Dev-Subject": "fixture-admin"}
            assert client.get("/api/v1/me", headers=headers).status_code == 503
            replay_current(factory, settings, identity)
            assert client.get("/api/v1/me", headers=headers).status_code == 503
            with factory() as session:
                assert session.get(Document, personal["document_id"]).lifecycle == "purged"
                row = session.get(PersonalPurge, receipt["id"])
                assert aware(row.backup_deadline_at) == aware(
                    datetime.fromisoformat(receipt["backup_deadline_at"])
                )
                assert session.get(DocumentVersion, personal["version_id"]).object_id is None
            assert not FileStore(settings).path(object_reference(private_object_id)).exists()
            open_recovery(factory, settings, identity, r.provider)
            assert client.get("/api/v1/me", headers=headers).status_code == 200
            assert client.get("/api/v1/admin/recovery-runs", headers=headers).status_code == 200
        r.http_evidence.extend(restored_http)
        assert r.request("GET", "/api/v1/me").status_code == 503
        with pytest.raises(ApiError) as blocked:
            file_worker.run_one(r.factory, r.settings)
        assert blocked.value.code in {"CONTROL_REPLAY_REQUIRED", "RESTORE_ISOLATED"}
        with factory() as session:
            deadline = aware(session.get(PersonalPurge, receipt["id"]).backup_deadline_at)
        monkeypatch.setattr("app.restart.backups.now", lambda: deadline + timedelta(seconds=1))
        monkeypatch.setattr("app.restart.purge.now", lambda: deadline + timedelta(seconds=1))
        purge.run_purge(factory, settings, receipt["id"])
        assert not BackupStore(settings).path(backup_id).exists()
    step(
        "isolated_replay_open_and_backup_retirement",
        restored_database=r.engine.dialect.name,
        private_bytes_removed_before_open=True,
        old_runtime_blocked=True,
        backup_retired=True,
    )


def test_empty_start_governance_purge_and_isolated_recovery(runtime, tmp_path, monkeypatch):
    stage_flow(runtime, tmp_path, monkeypatch)


def test_native_empty_start_governance_purge_and_isolated_recovery(
    postgres_runtime, tmp_path, monkeypatch
):
    stage_flow(postgres_runtime, tmp_path, monkeypatch)
