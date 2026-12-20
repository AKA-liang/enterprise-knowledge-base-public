import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from scripts import local_docker_runtime

pytestmark = pytest.mark.acceptance("BOOT01", "BOOT02", "LIFE01")

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("local_docker_host", ROOT / "scripts/local_docker.py")
host = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(host)


def test_copy_fingerprint_compares_timestamp_instants_across_server_timezones(postgres_runtime):
    with postgres_runtime.engine.connect() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
        connection.execute(text("SET TIME ZONE 'Asia/Shanghai'"))
        original = local_docker_runtime.table_fingerprints(connection, [schema])
        connection.execute(text("SET TIME ZONE 'UTC'"))
        copy = local_docker_runtime.table_fingerprints(connection, [schema])
    assert original == copy
    assert original[f"{schema}.users"]["rows"] == 1


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@remote/rag_restart_test",
        "postgresql+psycopg://u:p@127.0.0.1/rag_restart",
        "postgresql+psycopg://u:p@127.0.0.1/rag_restart_test?options=-csearch_path=public",
        "sqlite:///personal.db",
    ],
)
def test_local_docker_refuses_remote_main_and_ambiguous_sources(url):
    with pytest.raises(ValueError):
        host.require_source_url(url)


def test_local_docker_accepts_only_explicit_loopback_test_source():
    assert (
        host.require_source_url("postgresql+psycopg://u:p@127.0.0.1:15432/rag_restart_test").port
        == 15432
    )


def test_raw_runtime_env_preserves_literal_credentials_and_rejects_extra_lines(tmp_path):
    target = tmp_path / "runtime.env"
    host.write_env(target, {"TOKEN": "literal$secret#part'quote"})
    assert target.read_text() == "TOKEN=literal$secret#part'quote\n"
    with pytest.raises(ValueError):
        host.write_env(target, {"TOKEN": "first\nRESTART_AUTH_MODE=dev"})
    assert target.read_text() == "TOKEN=literal$secret#part'quote\n"


def test_local_realm_preserves_disabled_owner_subjects_and_uses_pkce():
    users = [
        {
            "subject": "old-personal-owner",
            "username": "owner",
            "display_name": "Owner",
            "status": "disabled",
        }
    ]
    realm = host.realm_configuration(
        users, "rag-restart-personal-test", {"old-personal-owner": "test-secret"}, "service-secret"
    )
    owner = realm["users"][0]
    assert owner["id"] == "old-personal-owner" and not owner["enabled"]
    assert owner["attributes"]["rag_restart_instance"] == ["rag-restart-personal-test"]
    web = next(c for c in realm["clients"] if c["clientId"] == "rag-restart-web")
    assert web["attributes"]["pkce.code.challenge.method"] == "S256"
    assert not web["directAccessGrantsEnabled"]
    assert not any("*" in redirect for redirect in web["redirectUris"])
    assert not realm["registrationAllowed"] and not realm["loginWithEmailAllowed"]


def test_lan_realm_keeps_loopback_and_exact_browser_callbacks(monkeypatch):
    monkeypatch.setattr(host, "PUBLIC", "http://10.0.0.15:18084")
    realm = host.realm_configuration([], "rag-restart-test", {}, "test-secret")
    browser = next(c for c in realm["clients"] if c["clientId"] == "rag-restart-web")
    assert set(browser["webOrigins"]) == {"http://127.0.0.1:18084", "http://10.0.0.15:18084"}
    for origin in browser["webOrigins"]:
        assert origin + "/silent-renew.html" in browser["redirectUris"]
        assert origin + "/logout-callback.html" in browser["attributes"][
            "post.logout.redirect.uris"
        ].split("##")
    assert not any("*" in redirect for redirect in browser["redirectUris"])
    assert browser["attributes"]["pkce.code.challenge.method"] == "S256"


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "8.8.8.8", "169.254.1.2"])
def test_lan_configuration_rejects_non_lan_bindings(tmp_path, address):
    path = tmp_path / "lan.env"
    path.write_text(f"RAG_LAN_ADDRESS={address}\n")
    with pytest.raises(ValueError):
        host.configured_lan_address(path)


def test_lan_configuration_is_opt_in_and_uses_private_address(tmp_path):
    path = tmp_path / "lan.env"
    assert host.configured_lan_address(path) is None
    path.write_text("RAG_LAN_ADDRESS=10.0.0.15\n")
    assert host.configured_lan_address(path) == "10.0.0.15"


def snapshot(tmp_path, members, expected):
    folder = tmp_path / "snapshot"
    folder.mkdir()
    (folder / "source.json").write_text(
        json.dumps({"snapshot_id": "owned-copy", "files": expected})
    )
    with tarfile.open(folder / "personal-files.tar", "w") as archive:
        for name, payload, kind in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return folder


@pytest.mark.parametrize(
    "failure", ["outside", "unexpected", "symlink", "checksum", "missing", "duplicate"]
)
def test_local_copy_rejects_unsafe_or_incomplete_archive(failure, tmp_path):
    payload = b"keep the original"
    name = "data/original.txt"
    expected = {name: hashlib.sha256(payload).hexdigest()}
    members = [(name, payload, tarfile.REGTYPE)]
    if failure == "outside":
        members = [("../outside.txt", payload, tarfile.REGTYPE)]
    elif failure == "unexpected":
        members = [("data/other.txt", payload, tarfile.REGTYPE)]
    elif failure == "symlink":
        members = [(name, payload, tarfile.SYMTYPE)]
    elif failure == "checksum":
        members = [(name, b"changed", tarfile.REGTYPE)]
    elif failure == "missing":
        members = []
    elif failure == "duplicate":
        members *= 2
    source = snapshot(tmp_path, members, expected)
    target = tmp_path / "runtime"
    target.mkdir()
    with pytest.raises(ValueError):
        local_docker_runtime.import_files(source, target)
    assert not (tmp_path / "outside.txt").exists()
    assert not (target / ".copy-complete.json").exists()


def test_local_copy_refuses_existing_data_and_other_snapshot_marker(tmp_path):
    source = snapshot(tmp_path, [], {})
    target = tmp_path / "runtime"
    target.mkdir()
    original = target / "existing.txt"
    original.write_text("existing personal data")
    with pytest.raises(ValueError):
        local_docker_runtime.import_files(source, target)
    assert original.read_text() == "existing personal data"
    (target / ".copy-complete.json").write_text(json.dumps({"snapshot_id": "other-copy"}))
    with pytest.raises(ValueError):
        local_docker_runtime.import_files(source, target)
    assert original.read_text() == "existing personal data"


@pytest.mark.parametrize("kind", ["native", "main", "production", "wrong_owner"])
def test_rescan_copy_refuses_original_or_unowned_environment_before_connecting(
    kind, tmp_path, monkeypatch
):
    source = tmp_path / "snapshot"
    target = tmp_path / "runtime"
    source.mkdir()
    target.mkdir()
    (source / "source.json").write_text(
        json.dumps({"snapshot_id": "copy", "instance_id": "original"})
    )
    (target / ".copy-complete.json").write_text(json.dumps({"snapshot_id": "copy"}))
    settings = SimpleNamespace(
        database_url=SecretStr("postgresql+psycopg://u:p@postgres/rag_restart_docker_local"),
        environment="local",
        instance_id="original",
    )
    if kind == "native":
        settings.database_url = SecretStr(
            "postgresql+psycopg://u:p@127.0.0.1/rag_restart_docker_local"
        )
    elif kind == "main":
        settings.database_url = SecretStr("postgresql+psycopg://u:p@postgres/rag_restart")
    elif kind == "production":
        settings.environment = "production"
    else:
        settings.instance_id = "other"
    monkeypatch.setattr(local_docker_runtime, "RestartSettings", lambda: settings)
    monkeypatch.setattr(
        local_docker_runtime,
        "create_database",
        lambda _: pytest.fail("must refuse before any database access"),
    )
    with pytest.raises(ValueError, match="verified independent"):
        local_docker_runtime.rescan_copy(source, target)
