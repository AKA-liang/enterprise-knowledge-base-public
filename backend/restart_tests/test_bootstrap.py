import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, inspect, select, text

from app.core.errors import ApiError
from app.restart.cli import bootstrap, initialize
from app.restart.config import RestartSettings
from app.restart.database import create_database, verify_database
from app.restart.models import Base, Installation, User


@pytest.mark.acceptance("BOOT01")
def test_empty_initialization_repeat_and_no_legacy_workers(runtime):
    initialize(runtime.settings, runtime.engine)
    tables = set(inspect(runtime.engine).get_table_names())
    assert tables == {table.name for table in Base.metadata.tables.values()} | {"alembic_version"}
    assert "documents" in tables and "messages" not in tables
    assert "customer_units" in tables and "document_versions" in tables
    paths = set(runtime.app.openapi()["paths"])
    assert not any("publication" in p or "offboarding" in p for p in paths)
    assert "/api/v1/documents" in paths and "/api/v1/uploads" in paths
    assert runtime.app.openapi()["paths"]["/api/v1/public/sessions"]["post"]["security"] == []
    assert runtime.client.get("/health/ready").json()["legacy_workers_enabled"] is False
    response = runtime.request("GET", "/api/v1/documents")
    assert response.status_code == 200 and response.json()["items"] == []
    assert runtime.settings.queue_prefix.startswith("rag-restart-")
    assert runtime.settings.object_root != Path("data/objects").resolve()


def test_refuse_legacy_and_wrong_installation(runtime, tmp_path):
    other = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with other.begin() as conn:
        conn.execute(text("CREATE TABLE documents(id TEXT PRIMARY KEY)"))
    with pytest.raises(RuntimeError, match="without a restart"):
        verify_database(other, runtime.settings.instance_id, allow_empty=True, require_head=False)
    with pytest.raises(RuntimeError, match="does not match"):
        verify_database(runtime.engine, "rag-restart-another")
    with runtime.factory() as db:
        assert db.get(Installation, 1).instance_id == runtime.settings.instance_id
    other.dispose()


def test_bootstrap_validates_exact_subject_and_does_not_overwrite(runtime):
    with runtime.factory() as db:
        assert (
            bootstrap(
                db, runtime.settings, runtime.provider, username="ADMIN", subject="fixture-admin"
            )
            == runtime.admin_id
        )
        with pytest.raises(ApiError) as mismatch:
            bootstrap(
                db, runtime.settings, runtime.provider, username="somebody", subject="fixture-admin"
            )
        assert mismatch.value.code == "IDENTITY_BINDING_MISMATCH"
        assert len(list(db.scalars(select(User)))) == 1


def test_configuration_never_falls_back_to_app_database(monkeypatch):
    monkeypatch.setenv("APP_DATABASE_URL", "sqlite:///data/dev.db")
    for key in list(os.environ):
        if key.startswith("RESTART_"):
            monkeypatch.delenv(key)
    with pytest.raises(ValidationError):
        RestartSettings(_env_file=None)
    with pytest.raises(ValidationError):
        RestartSettings(
            _env_file=None,
            database_url="postgresql+psycopg://localhost/rag",
            command_hmac_secret="test-only-command-signing-secret-0001",
        )
    with pytest.raises(ValidationError):
        RestartSettings(
            _env_file=None,
            environment="production",
            auth_mode="dev",
            database_url="postgresql+psycopg://localhost/rag_restart",
            command_hmac_secret="test-only-command-signing-secret-0001",
        )


def test_startup_rejects_missing_migrations(runtime, tmp_path):
    settings = runtime.settings.model_copy(
        update={
            "database_url": SecretStr(f"sqlite:///{tmp_path / 'empty.db'}"),
        }
    )
    engine = create_database(settings)
    with pytest.raises(RuntimeError):
        verify_database(engine, settings.instance_id)
    engine.dispose()
