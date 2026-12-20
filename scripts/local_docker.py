"""Explicit local Docker deployment; preserve the source profile and every old volume."""

# Repository paths must be installed before importing the existing local helpers.

import argparse
import hashlib
import json
import secrets
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/restart_tests")]

from app.restart.config import RestartSettings
from app.restart.control import verify_current
from app.restart.database import (
    HEAD,
    create_database,
    sessions,
    verify_database,
)
from app.restart.models import User
from app.restart.private_files import (
    no_links,
    restrict_new,
    verify_private,
)
from personal_runtime import instance_lock, private_record
from scripts.local_docker_runtime import table_fingerprints

PROFILE = ROOT / "data/restart-personal/local"
TARGET = ROOT / "data/restart-docker/local"
LAN_ENV = TARGET / "lan.env"


def configured_lan_address(path):
    if not path.exists():
        return None
    address = IPv4Address(dotenv_values(path, interpolate=False)["RAG_LAN_ADDRESS"])
    if (
        not address.is_private
        or address.is_loopback
        or address.is_unspecified
        or address.is_link_local
    ):
        raise ValueError("LAN access requires a private IPv4 address on this computer.")
    return str(address)


LAN_ADDRESS = configured_lan_address(LAN_ENV)
COMPOSE = ["docker", "compose", "-f", str(ROOT / "compose.local.yaml")]
if LAN_ADDRESS:
    COMPOSE += ["--env-file", str(LAN_ENV), "-f", str(ROOT / "compose.local.lan.yaml")]
PUBLIC = f"http://{LAN_ADDRESS or '127.0.0.1'}:18084"
IDENTITY = f"http://{LAN_ADDRESS or '127.0.0.1'}:18082"
DATABASE = "rag_restart_docker_local"


def write_json(path, value):
    pending = path.with_suffix(path.suffix + ".new")
    pending.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    pending.replace(path)


def write_env(path, values):
    lines = []
    for key, value in values.items():
        value = str(value)
        if "\n" in value or "\r" in value or "\0" in value:
            raise ValueError("Multiline runtime configuration is not supported.")
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(args, label, *, stdin=None):
    print(f"Local Docker: {label}", flush=True)
    with (TARGET / f"{label}.log").open("ab") as log:
        result = subprocess.run(
            args, cwd=ROOT, stdin=stdin, stdout=log, stderr=log, check=False
        )
    if result.returncode:
        raise RuntimeError(f"{label} failed; inspect its private local log.")


def require_source_url(value):
    import re

    url = make_url(value)
    if (
        url.get_backend_name() != "postgresql"
        or url.host != "127.0.0.1"
        or not re.fullmatch(r"rag_restart_test(?:_[a-z0-9_]+)?", url.database or "")
        or url.query
    ):
        raise ValueError("Copy only the explicit loopback personal test database.")
    return url


def private_target():
    no_links(TARGET)
    if not TARGET.exists():
        TARGET.mkdir(parents=True)
        restrict_new(TARGET)
    verify_private(TARGET)
    return TARGET


def settings_for_source(base, saved, url):
    return RestartSettings(
        _env_file=None,
        **{
            **base.model_dump(),
            "database_url": url.update_query_dict(
                {"options": f"-csearch_path={saved['schema']}"}
            ).render_as_string(hide_password=False),
            "database_name": url.database,
            "instance_id": saved["instance_id"],
            "command_hmac_secret": saved["command_hmac_secret"],
            "data_root": PROFILE / "data",
            "control_root": PROFILE / "control",
            "backup_root": PROFILE / "backups",
            "backup_keyring_file": PROFILE / "keys/backup.json",
            "native_profile_root": PROFILE / "native",
            "agent_cache_root": PROFILE / "agent-cache",
        },
    )


def realm_configuration(users, instance, passwords, service_secret):
    origins = list(dict.fromkeys([PUBLIC, "http://127.0.0.1:18084"]))
    audience = {
        "name": "knowledge-api-audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.client.audience": "rag-restart-api",
            "access.token.claim": "true",
        },
    }
    browser = {
        "clientId": "rag-restart-web",
        "enabled": True,
        "publicClient": True,
        "standardFlowEnabled": True,
        "directAccessGrantsEnabled": False,
        "redirectUris": [
            origin + path
            for origin in origins
            for path in ("", "/", "/silent-renew.html")
        ],
        "webOrigins": origins,
        "attributes": {
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": "##".join(
                origin + "/logout-callback.html" for origin in origins
            ),
        },
        "protocolMappers": [audience],
    }
    return {
        "realm": "rag-restart",
        "enabled": True,
        "displayName": "知识库 · 本地测试登录",
        "sslRequired": "none",
        "registrationAllowed": False,
        "registrationEmailAsUsername": False,
        "loginWithEmailAllowed": False,
        "duplicateEmailsAllowed": True,
        "editUsernameAllowed": False,
        "resetPasswordAllowed": False,
        "bruteForceProtected": True,
        "clients": [
            browser,
            {"clientId": "rag-restart-api", "enabled": True, "bearerOnly": True},
            {
                "clientId": "rag-restart-admin",
                "enabled": True,
                "publicClient": False,
                "secret": service_secret,
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
            },
            {**browser, "clientId": "rag-restart-agent"},
        ],
        "users": [
            {
                "id": user["subject"],
                "username": user["username"],
                "firstName": user["display_name"],
                "lastName": user["display_name"],
                "enabled": user["status"] == "active",
                "attributes": {"rag_restart_instance": [instance]},
                "credentials": [
                    {
                        "type": "password",
                        "value": passwords[user["subject"]],
                        "temporary": False,
                    }
                ],
            }
            for user in users
        ],
    }


def prepare():
    private_target()
    if (TARGET / "prepared.json").exists():
        return json.loads((TARGET / "prepared.json").read_bytes())
    if any(TARGET.iterdir()):
        raise ValueError(
            "Partial preparation exists; inspect it before retrying or replacing it."
        )
    base = RestartSettings()
    url = require_source_url(
        dotenv_values(ROOT / ".env.restart.test")["RESTART_TEST_POSTGRES_URL"]
    )
    saved = private_record(PROFILE)
    if saved is None:
        raise ValueError("The owned existing personal profile is required.")
    settings = settings_for_source(base, saved, url)
    state = {"snapshot_id": str(uuid4()), "prepared_at": datetime.now(UTC).isoformat()}
    with instance_lock(PROFILE):
        engine = create_database(settings)
        try:
            verify_database(engine, settings.instance_id, require_head=False)
            with engine.connect() as connection:
                if connection.scalar(
                    text("SELECT version_num FROM alembic_version")
                ) not in {HEAD, "20261020_e002"}:
                    raise ValueError("Unsupported source schema for a local copy.")
            with sessions(engine)() as db:
                verify_current(db, settings)
                users = [
                    {
                        "id": str(u.id),
                        "subject": u.idp_subject,
                        "username": u.login_key,
                        "display_name": u.display_name,
                        "status": u.status,
                        "kind": u.account_kind,
                    }
                    for u in db.scalars(select(User))
                    if u.idp_subject
                ]
            with engine.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                snapshot = conn.scalar(text("SELECT pg_export_snapshot()"))
                schemas = [saved["schema"], engine.restart_business_schema]
                tables = table_fingerprints(conn, schemas)
                write_env(
                    TARGET / "source-postgres.env",
                    {
                        "PGHOST": "host.docker.internal",
                        "PGPORT": url.port or 5432,
                        "PGUSER": url.username,
                        "PGPASSWORD": url.password,
                        "PGDATABASE": url.database,
                        "PGCONNECT_TIMEOUT": 5,
                    },
                )
                run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--env-file",
                        str(TARGET / "source-postgres.env"),
                        "--mount",
                        f"type=bind,src={TARGET},dst=/snapshot",
                        "postgres:17-alpine",
                        "pg_dump",
                        "--format=custom",
                        "--no-owner",
                        "--no-acl",
                        f"--snapshot={snapshot}",
                        *[f"--schema={schema}" for schema in schemas],
                        "--file=/snapshot/personal-database.dump",
                    ],
                    "snapshot-database",
                )
                files = {}
                with tarfile.open(TARGET / "personal-files.tar", "w") as archive:
                    for folder in ("data", "control", "backups", "keys"):
                        for path in sorted((PROFILE / folder).rglob("*")):
                            no_links(path)
                            if path.is_file():
                                name = path.relative_to(PROFILE).as_posix()
                                files[name] = hashlib.sha256(
                                    path.read_bytes()
                                ).hexdigest()
                                archive.add(path, arcname=name, recursive=False)
                with sessions(engine)() as db:
                    verify_current(db, settings)
                if any(
                    hashlib.sha256((PROFILE / n).read_bytes()).hexdigest() != h
                    for n, h in files.items()
                ):
                    raise ValueError("The source changed while being copied.")
                write_json(
                    TARGET / "source.json",
                    {
                        **state,
                        "instance_id": saved["instance_id"],
                        "schemas": schemas,
                        "tables": tables,
                        "files": files,
                        "users": users,
                    },
                )
        finally:
            engine.dispose()
    passwords = {user["subject"]: secrets.token_urlsafe(24) for user in users}
    credentials = {
        "web_url": PUBLIC,
        "identity_url": IDENTITY,
        "bootstrap_username": "local-bootstrap",
        "bootstrap_password": secrets.token_urlsafe(32),
        "accounts": [{**u, "password": passwords[u["subject"]]} for u in users],
    }
    write_json(TARGET / "credentials.json", credentials)
    db_admin, app_pass, identity_pass, service_secret = [
        secrets.token_urlsafe(32) for _ in range(4)
    ]
    write_env(
        TARGET / "postgres.env",
        {
            "POSTGRES_USER": "rag_local_admin",
            "POSTGRES_PASSWORD": db_admin,
            "POSTGRES_DB": DATABASE,
        },
    )
    (TARGET / "postgres-init.sql").write_text(
        f"CREATE ROLE rag_app LOGIN PASSWORD '{app_pass}';\n"
        f"ALTER DATABASE {DATABASE} OWNER TO rag_app;\n"
        f"CREATE ROLE rag_identity LOGIN PASSWORD '{identity_pass}';\n"
        "CREATE DATABASE rag_restart_identity OWNER rag_identity;\n",
        encoding="utf-8",
    )
    write_env(
        TARGET / "identity.env",
        {
            "KC_DB": "postgres",
            "KC_DB_URL": "jdbc:postgresql://postgres:5432/rag_restart_identity",
            "KC_DB_USERNAME": "rag_identity",
            "KC_DB_PASSWORD": identity_pass,
            "KC_HOSTNAME": IDENTITY,
            "KC_HTTP_ENABLED": "true",
            "KC_HEALTH_ENABLED": "true",
            "KC_BOOTSTRAP_ADMIN_USERNAME": credentials["bootstrap_username"],
            "KC_BOOTSTRAP_ADMIN_PASSWORD": credentials["bootstrap_password"],
            "JAVA_OPTS_KC_HEAP": "-Xms128m -Xmx512m",
        },
    )
    (TARGET / "realm").mkdir()
    write_json(
        TARGET / "realm/rag-restart-realm.json",
        realm_configuration(
            users,
            saved["instance_id"],
            passwords,
            service_secret,
        ),
    )
    runtime = {
        "RESTART_ENVIRONMENT": "local",
        "RESTART_DATABASE_URL": f"postgresql+psycopg://rag_app:{app_pass}@postgres:5432/{DATABASE}?options=-csearch_path%3D{saved['schema']}",
        "RESTART_DATABASE_NAME": DATABASE,
        "RESTART_INSTANCE_ID": saved["instance_id"],
        "RESTART_COMMAND_HMAC_SECRET": saved["command_hmac_secret"],
        "RESTART_AUTH_MODE": "oidc",
        "RESTART_OIDC_ISSUER": IDENTITY + "/realms/rag-restart",
        "RESTART_OIDC_AUDIENCE": "rag-restart-api",
        "RESTART_OIDC_JWKS_URL": "http://identity:8080/realms/rag-restart/protocol/openid-connect/certs",
        "RESTART_KEYCLOAK_BASE_URL": "http://identity:8080",
        "RESTART_KEYCLOAK_REALM": "rag-restart",
        "RESTART_KEYCLOAK_ADMIN_CLIENT_ID": "rag-restart-admin",
        "RESTART_KEYCLOAK_ADMIN_CLIENT_SECRET": service_secret,
        "RESTART_CORS_ORIGINS": json.dumps([PUBLIC]),
        "RESTART_DATA_ROOT": "/runtime/data",
        "RESTART_CONTROL_ROOT": "/runtime/control",
        "RESTART_BACKUP_ROOT": "/runtime/backups",
        "RESTART_BACKUP_KEYRING_FILE": "/runtime/keys/backup.json",
        "RESTART_NATIVE_PROFILE_ROOT": "/runtime/native",
        "RESTART_AGENT_CACHE_ROOT": "/runtime/agent-cache",
        "RESTART_SCANNER_MODE": "clamav",
        "RESTART_SCANNER_HOST": "scanner",
        "RESTART_SCANNER_RESTRICTED_SERVICE": "true",
        "RESTART_OFFICE_EXECUTABLE": "/usr/bin/soffice",
        "RESTART_OCR_MODE": "unavailable",
        "RESTART_AGENT_PUBLIC_BASE_URL": "http://127.0.0.1:18083",
    }
    for name in type(base).model_fields:
        if name.startswith(("chat_", "web_")) or name == "ocr_reliable_threshold":
            value = getattr(base, name)
            if hasattr(value, "get_secret_value"):
                value = value.get_secret_value()
            if isinstance(value, bool):
                value = str(value).lower()
            runtime["RESTART_" + name.upper()] = value
    write_env(TARGET / "runtime.env", runtime)
    state.update(
        {
            "model": base.chat_model,
            "config_sha256": hashlib.sha256(
                (ROOT / ".env.restart").read_bytes()
            ).hexdigest(),
            "database_dump_sha256": hashlib.sha256(
                (TARGET / "personal-database.dump").read_bytes()
            ).hexdigest(),
            "old_volumes": subprocess.check_output(
                ["docker", "volume", "ls", "--format", "{{.Name}}"], text=True
            ).splitlines(),
        }
    )
    write_json(TARGET / "prepared.json", state)
    return state


def configure_identity():
    if (TARGET / "identity-configured.json").exists():
        return
    credentials = json.loads((TARGET / "credentials.json").read_bytes())
    source = json.loads((TARGET / "source.json").read_bytes())
    with httpx.Client(timeout=10, trust_env=False) as client:
        response = client.post(
            IDENTITY + "/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": credentials["bootstrap_username"],
                "password": credentials["bootstrap_password"],
            },
        )
        response.raise_for_status()
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        base = IDENTITY + "/admin/realms/rag-restart"
        response = client.get(base + "/users/profile")
        response.raise_for_status()
        profile = response.json()
        for attribute in profile["attributes"]:
            if attribute["name"] == "email":
                attribute.pop("required", None)
        for name in ("rag_restart_operation", "rag_restart_instance"):
            profile["attributes"] = [
                a for a in profile["attributes"] if a["name"] != name
            ]
            profile["attributes"].append(
                {
                    "name": name,
                    "permissions": {"view": ["admin"], "edit": ["admin"]},
                    "multivalued": False,
                }
            )
        client.put(base + "/users/profile", json=profile).raise_for_status()
        clients = client.get(base + "/clients").json()
        by_name = {entry["clientId"]: entry["id"] for entry in clients}
        service = client.get(
            base + f"/clients/{by_name['rag-restart-admin']}/service-account-user"
        ).json()
        roles = client.get(
            base + f"/clients/{by_name['realm-management']}/roles"
        ).json()
        client.post(
            base
            + f"/users/{service['id']}/role-mappings/clients/{by_name['realm-management']}",
            json=[
                role
                for role in roles
                if role["name"]
                in {"view-users", "query-users", "manage-users", "view-realm"}
            ],
        ).raise_for_status()
        for user in source["users"]:
            response = client.get(base + "/users/" + user["subject"])
            response.raise_for_status()
            actual = response.json()
            if (
                actual["id"] != user["subject"]
                or actual["username"] != user["username"]
            ):
                raise ValueError(
                    "Imported account binding differs from its original owner."
                )
            actual.setdefault("attributes", {})["rag_restart_instance"] = [
                source["instance_id"]
            ]
            client.put(
                base + "/users/" + user["subject"], json=actual
            ).raise_for_status()
    write_json(
        TARGET / "identity-configured.json",
        {"subjects_preserved": len(source["users"]), "configured": True},
    )


def wait_http(url, *, seconds=180):
    deadline = time.monotonic() + seconds
    with httpx.Client(timeout=5, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(2)
    raise RuntimeError("Local service readiness timed out.")


def require_engine():
    """Fail before preparing data or building when the local engine is absent."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("Docker engine is unavailable.")
    except (OSError, subprocess.SubprocessError, RuntimeError):
        raise RuntimeError(
            "Start Docker Desktop's Linux engine, then run pnpm.cmd docker:up. "
            "Use pnpm.cmd docker:doctor for read-only diagnosis; existing data is retained."
        ) from None


def up():
    require_engine()
    state = prepare()
    build_compose = COMPOSE if LAN_ADDRESS else ["docker", "compose"]
    run([*build_compose, "build", "api", "web"], "build-current")
    run(
        [sys.executable, str(ROOT / "scripts/spark/tunnel.py"), "start-if-configured"],
        "start-gpu-tunnel",
    )
    run([*COMPOSE, "up", "-d", "--wait", "postgres"], "start-database")
    if not (TARGET / "database-copied.json").exists():
        if (
            hashlib.sha256((TARGET / "personal-database.dump").read_bytes()).hexdigest()
            != state["database_dump_sha256"]
        ):
            raise ValueError("The database snapshot checksum changed.")
        with (TARGET / "personal-database.dump").open("rb") as stream:
            run(
                [
                    *COMPOSE,
                    "exec",
                    "-T",
                    "postgres",
                    "pg_restore",
                    "--username=rag_local_admin",
                    f"--dbname={DATABASE}",
                    "--role=rag_app",
                    "--no-owner",
                    "--no-acl",
                    "--single-transaction",
                    "--exit-on-error",
                ],
                "copy-database",
                stdin=stream,
            )
        write_json(
            TARGET / "database-copied.json",
            {"snapshot_id": state["snapshot_id"], "copied": True},
        )
    run(
        [
            *COMPOSE,
            "run",
            "--rm",
            "--no-deps",
            "--user",
            "0:0",
            "-v",
            f"{TARGET}:/snapshot:ro",
            "api",
            "python",
            "/app/scripts/local_docker_runtime.py",
            "import-files",
        ],
        "copy-files",
    )
    if not (TARGET / "copy-verified.json").exists():
        run(
            [
                *COMPOSE,
                "run",
                "--rm",
                "--no-deps",
                "-v",
                f"{TARGET}:/snapshot:ro",
                "api",
                "python",
                "/app/scripts/local_docker_runtime.py",
                "verify-copy",
            ],
            "verify-copy",
        )
        write_json(
            TARGET / "copy-verified.json",
            {"snapshot_id": state["snapshot_id"], "verified": True},
        )
    # Stop application processes before an explicit additive schema upgrade.
    # Original profile data and the copied local volumes are retained.
    run(
        [
            *COMPOSE,
            "stop",
            "api",
            "files",
            "chat",
            "sources",
            "retention",
            "purge",
            "agent-cache",
            "embeddings",
        ],
        "stop-for-migration",
    )
    run(
        [
            *COMPOSE,
            "run",
            "--rm",
            "--no-deps",
            "api",
            "python",
            "-m",
            "app.restart.cli",
            "init",
        ],
        "migrate-local",
    )
    run([*COMPOSE, "up", "-d", "identity", "scanner"], "start-dependencies")
    wait_http(IDENTITY + "/realms/rag-restart/.well-known/openid-configuration")
    configure_identity()
    run([*COMPOSE, "up", "-d", "--wait", "--wait-timeout", "600"], "start-application")
    run(
        [
            *COMPOSE,
            "run",
            "--rm",
            "--no-deps",
            "-v",
            f"{TARGET}:/snapshot:ro",
            "api",
            "python",
            "/app/scripts/local_docker_runtime.py",
            "rescan-copy",
        ],
        "rescan-copy",
    )
    wait_http(PUBLIC)
    if (
        hashlib.sha256((ROOT / ".env.restart").read_bytes()).hexdigest()
        != state["config_sha256"]
    ):
        raise ValueError("The original model configuration changed during deployment.")
    current_volumes = set(
        subprocess.check_output(
            ["docker", "volume", "ls", "--format", "{{.Name}}"], text=True
        ).splitlines()
    )
    if not set(state["old_volumes"]) <= current_volumes:
        raise ValueError("An original Docker volume is missing.")
    write_json(
        TARGET / "running.json",
        {
            "url": PUBLIC,
            "model": state["model"],
            "local_only": True,
            "original_config_unchanged": True,
            "old_volumes_preserved": True,
        },
    )
    print(
        f"Local Docker ready: {PUBLIC}\nCredentials: {TARGET / 'credentials.json'}",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "up", "stop", "status"])
    args = parser.parse_args()
    if args.action == "prepare":
        prepare()
    elif args.action == "up":
        up()
    elif args.action == "stop":
        if not (TARGET / "prepared.json").exists():
            raise ValueError("No owned local Docker deployment is prepared.")
        private_target()
        run([*COMPOSE, "stop", "--timeout", "150"], "stop-application")
        run(
            [sys.executable, str(ROOT / "scripts/spark/tunnel.py"), "stop"],
            "stop-gpu-tunnel",
        )
        print(
            "Stopped. Database, originals, versions, keys and all old volumes are retained."
        )
    else:
        subprocess.run([*COMPOSE, "ps"], cwd=ROOT, check=True)
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/spark/tunnel.py"), "status"],
            cwd=ROOT,
            check=True,
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - deployment failures must not expose credentials
        detail = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError))
            else "inspect private local receipts"
        )
        print(
            f"Local Docker stopped: {type(exc).__name__}: {detail}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
