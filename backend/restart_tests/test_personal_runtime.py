from uuid import uuid4

import pytest
from personal_runtime import (
    instance_lock,
    personal_directory,
    private_record,
    resume_provider,
    save_private_record,
)
from pydantic import SecretStr

pytestmark = pytest.mark.acceptance("BOOT01", "LIFE01")


def test_personal_profile_reuses_exact_private_owner_record_and_keeps_existing_files(
    runtime, tmp_path
):
    root = tmp_path / "project"
    folder = personal_directory(root / "data/restart-personal/local", root=root)
    settings = runtime.settings.model_copy(
        update={
            "instance_id": "rag-restart-personal-" + uuid4().hex[:12],
            "command_hmac_secret": SecretStr(uuid4().hex + uuid4().hex),
        }
    )
    schema = "restart_personal_" + uuid4().hex
    save_private_record(folder, settings, schema)
    original = folder / "personal-file.md"
    original.write_text("Keep every admitted version.", encoding="utf-8")
    assert personal_directory(folder, root=root) == folder
    saved = private_record(folder)
    assert saved["schema"] == schema and saved["instance_id"] == settings.instance_id
    assert saved["command_hmac_secret"] == settings.command_hmac_secret.get_secret_value()
    assert original.read_text() == "Keep every admitted version."
    with pytest.raises(FileExistsError):
        save_private_record(folder, settings, schema)


def test_personal_profile_rejects_outside_paths_and_unknown_existing_directory(tmp_path):
    root = tmp_path / "project"
    with pytest.raises(ValueError):
        personal_directory(tmp_path / "outside", root=root)
    folder = personal_directory(root / "data/restart-personal/local", root=root)
    (folder / "unknown.txt").write_text("Do not adopt or delete this directory.")
    with pytest.raises(ValueError):
        personal_directory(folder, root=root)
    assert (folder / "unknown.txt").exists()


def test_personal_instance_lock_refuses_two_running_owners(tmp_path):
    folder = personal_directory(tmp_path / "data/restart-personal/local", root=tmp_path)
    with instance_lock(folder), pytest.raises(ValueError), instance_lock(folder):
        pass
    with instance_lock(folder):
        assert (folder / ".runtime.lock").exists()


def test_recreated_personal_app_reuses_employee_binding_and_private_file_version(runtime):
    import hashlib

    from conftest import FakeIdentityProvider
    from fastapi.testclient import TestClient
    from knowledge_fixtures import upload

    from app.restart.application import create_app
    from app.restart.database import verify_database

    r = runtime
    data = b"A durable employee-private original; saved value 73."
    item = upload(r, {"id": r.admin_id}, data, filename="personal.md")
    provider = FakeIdentityProvider(r.settings.instance_id)
    provider.users.clear()
    resume_provider(r.factory, provider)
    assert provider.get("fixture-admin").enabled
    verify_database(r.engine, r.settings.instance_id)
    with TestClient(create_app(r.settings, engine=r.engine, provider=provider)) as client:
        headers = {"X-Dev-Subject": "fixture-admin", "Idempotency-Key": str(uuid4())}
        view = client.get(f"/api/v1/documents/{item['document_id']}", headers=headers)
        assert view.status_code == 200
        assert view.json()["original_uploader_id"] == r.admin_id
        assert view.json()["current_version_id"] == item["version_id"]
        assert view.json()["first_shared_at"] is None and not view.json()["scope_states"]
        grant = client.post(
            "/api/v1/document-content-grants",
            json={
                "document_id": item["document_id"],
                "version_id": item["version_id"],
                "purpose": "download",
            },
            headers=headers,
        )
        assert grant.status_code == 201
        original = client.get(grant.json()["content_url"], headers=headers)
        assert original.status_code == 200
        assert hashlib.sha256(original.content).digest() == hashlib.sha256(data).digest()
