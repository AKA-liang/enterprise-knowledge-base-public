"""Default entry points cannot revive the retired stack or initialize data on boot."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_default_asgi_alias_uses_current_routes_and_never_initializes_a_database(tmp_path):
    database = tmp_path / "uninitialized.db"
    environment = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "backend"),
        "RESTART_ENVIRONMENT": "test",
        "RESTART_DATABASE_URL": f"sqlite:///{database.as_posix()}",
        "RESTART_DATABASE_NAME": "rag_restart_test",
        "RESTART_INSTANCE_ID": "rag-restart-entry-test",
        "RESTART_AUTH_MODE": "dev",
        "RESTART_COMMAND_HMAC_SECRET": "test-only-entry-command-secret-0001",
        "RESTART_DATA_ROOT": str(tmp_path / "data"),
        "RESTART_CONTROL_ROOT": str(tmp_path / "control"),
        "RESTART_BACKUP_ROOT": str(tmp_path / "backups"),
    }
    code = """
import json, sqlite3, sys
from fastapi.testclient import TestClient
from app.main import app
from app.restart_main import app as current
assert app is current
paths = app.openapi()['paths']
assert '/api/v1/agent/mcp' in paths and '/api/v1/knowledge/search' in paths
assert not any('research' in path or 'offboarding' in path for path in paths)
assert not any(name.startswith(('app.rag', 'app.db', 'app.api')) for name in sys.modules)
response = TestClient(app).get('/health/ready')
assert response.status_code == 503
database = sqlite3.connect(sys.argv[1])
assert database.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
print(json.dumps({'current': True, 'uninitialized_ready_status': response.status_code}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(database)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["current"] is True


def test_compose_uses_only_current_services_and_keeps_legacy_volumes_out_of_scope():
    config = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert config["name"] == "rag-restart"
    assert "volumes" not in config
    assert set(config["services"]) == {
        "api",
        "web",
        "files",
        "chat",
        "sources",
        "embeddings",
        "source-poller",
        "retention",
        "purge",
        "agent-cache",
    }
    for name, service in config["services"].items():
        assert service["restart"] == "no"
        if name not in {"api", "web"}:
            assert service["profiles"] == ["workers"]
            assert service["command"][:2] == ["python", "-m"]
            assert service["command"][2].startswith("app.restart.")
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:")
        for volume in service.get("volumes", []):
            assert volume.startswith(
                ("./data/restart:", "./data/restart-control:", "./data/restart-backups:")
            )
    assert "alembic upgrade" not in (ROOT / "backend/entrypoint.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "module",
    [
        "file_worker",
        "chat_worker",
        "source_worker",
        "embedding_worker",
        "source_poller",
        "retention",
        "purge",
        "agent_cache_worker",
    ],
)
def test_explicit_worker_help_does_not_load_runtime_credentials(module):
    result = subprocess.run(
        [sys.executable, "-m", "app.restart." + module, "--help"],
        cwd=ROOT / "backend",
        env={**os.environ, "RESTART_DATABASE_URL": "invalid-configuration-must-not-be-used"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "--once" in result.stdout
