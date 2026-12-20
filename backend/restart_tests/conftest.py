import hashlib
import json
import os
import re
import sys
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url

from app.core.errors import ApiError
from app.restart.application import create_app
from app.restart.backup_keys import initialize_keys
from app.restart.cli import bootstrap, initialize
from app.restart.config import RestartSettings
from app.restart.database import create_database, sessions
from app.restart.identity import ExternalIdentity, IdentityUnknown
from app.restart.models import (
    AuditEvent,
    Document,
    Installation,
    Operation,
    OutboxEvent,
    RoleAssignment,
    User,
)
from app.restart.schemas import login_key
from scripts.export_restart_case_runs import source_manifest


def pytest_collection_finish(session):
    session.config.restart_source_hash = source_manifest()[1]


def pytest_sessionfinish(session, exitstatus):
    if source_manifest()[1] != getattr(session.config, "restart_source_hash", source_manifest()[1]):
        raise pytest.UsageError("Restart implementation changed during verification; rerun checks.")


class FakeIdentityProvider:
    def __init__(self, instance_id):
        self.instance_id = instance_id
        self.users = {"fixture-admin": ExternalIdentity("fixture-admin", "admin", True)}
        self.create_count = 0
        self.mode = None
        self.before_create = None

    def get(self, subject):
        return self.users.get(subject)

    def find(self, username):
        return next((u for u in self.users.values() if u.username == login_key(username)), None)

    def create(self, *, operation_id, username, display_name, email, password, temporary=True):
        self.create_count += 1
        self.last_temporary = temporary
        if self.before_create:
            self.before_create()
        if self.mode == "unavailable":
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Identity service unavailable.")
        if self.mode == "unknown_before":
            raise IdentityUnknown
        user = ExternalIdentity(
            str(uuid4()), login_key(username), True, operation_id, self.instance_id
        )
        self.users[user.subject] = user
        if self.mode == "unknown_after":
            raise IdentityUnknown
        return user

    def set_enabled(self, subject, enabled):
        if self.mode == "unknown_before":
            raise IdentityUnknown
        self.users[subject] = replace(self.users[subject], enabled=enabled)
        if self.mode == "unknown_after":
            raise IdentityUnknown


def capture_http(client):
    evidence = []
    schema = client.app.openapi()
    routes = {
        path: re.compile(
            "^"
            + "/".join(
                "[^/]+" if part.startswith("{") else re.escape(part) for part in path.split("/")
            )
            + "$"
        )
        for path in schema["paths"]
    }

    def record(response):
        response.read()
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        error = payload.get("error", {})
        route = next(
            (
                path
                for path, pattern in routes.items()
                if response.request.method.lower() in schema["paths"][path]
                and pattern.fullmatch(response.request.url.path)
            ),
            None,
        )
        validated = False
        observation = {
            "method": response.request.method,
            "path": response.request.url.path,
            "http_status": response.status_code,
            "request_id": response.headers.get("X-Request-ID"),
            "operation_id": payload.get("operation_id"),
            "safe_error": error.get("code") if isinstance(error, dict) else None,
            "route": route,
            "response_schema_validated": False,
            "etag": response.headers.get("ETag"),
            "cache_control": response.headers.get("Cache-Control"),
        }
        # Adapter callbacks may catch exceptions; retain failures before validation.
        evidence.append(observation)
        if route:
            operation = schema["paths"][route][response.request.method.lower()]
            declared = operation["responses"].get(str(response.status_code))
            assert declared is not None, (
                f"Undocumented HTTP {response.status_code}: {response.request.method} {route}"
            )
            media_type = response.headers.get("Content-Type", "").split(";")[0]
            response_schema = declared.get("content", {}).get(media_type, {}).get("schema")
            if response_schema is not None and media_type == "application/json":
                Draft202012Validator(
                    {**response_schema, "components": schema["components"]},
                    format_checker=FormatChecker(),
                ).validate(payload)
                validated = True
            elif media_type in {"application/octet-stream", "image/png"}:
                assert response_schema and response_schema.get("format") == "binary"
                validated = True
            elif not response.content and not declared.get("content"):
                validated = True
        observation["response_schema_validated"] = validated

    client.event_hooks["response"].append(record)
    return evidence


def assert_contract_evidence(evidence):
    invalid = [
        (h["method"], h["route"], h["http_status"])
        for h in evidence
        if h["route"] and not h["response_schema_validated"]
    ]
    assert not invalid, f"Actual responses failed contract validation: {invalid}"


def initialize_empty_fixture(settings, engine):
    before = inspect(engine).get_table_names()
    assert before == [], "A restart fixture must begin in its own empty database/schema."
    initialize(settings, engine)
    with sessions(engine)() as db:
        counts = {
            model.__tablename__: db.scalar(select(func.count()).select_from(model))
            for model in (User, Document, Operation, AuditEvent, OutboxEvent)
        }
        assert not any(counts.values())
        installation = db.get(Installation, 1)
        assert installation.control_sequence == 0 and installation.recovery_state == "open"
    assert not any(settings.object_root.rglob("*"))
    return {"tables_before": before, "before_bootstrap_counts": counts, "control_sequence": 0}


@pytest.fixture
def runtime(tmp_path):
    settings = RestartSettings(
        _env_file=None,
        environment="test",
        auth_mode="dev",
        database_url=f"sqlite+pysqlite:///{tmp_path / 'restart.db'}",
        command_hmac_secret="test-only-command-signing-secret-0001",
        data_root=tmp_path / "data",
        backup_keyring_file=tmp_path / "keys" / "backup.json",
    )
    engine = create_database(settings)
    empty_start = initialize_empty_fixture(settings, engine)
    initialize_keys(settings)
    provider = FakeIdentityProvider(settings.instance_id)
    factory = sessions(engine)
    with factory() as db:
        admin_id = bootstrap(db, settings, provider, username="admin", subject="fixture-admin")
    app = create_app(settings, engine=engine, provider=provider)
    with TestClient(app, raise_server_exceptions=False) as client:
        http_evidence = capture_http(client)

        def request(method, path, body=None, *, key=None, revision=None, subject="fixture-admin"):
            headers = {"X-Dev-Subject": subject, "Idempotency-Key": key or str(uuid4())}
            if revision is not None:
                headers["If-Match"] = f'"v{revision}"'
            return client.request(method, path, json=body, headers=headers)

        yield SimpleNamespace(
            settings=settings,
            engine=engine,
            factory=factory,
            provider=provider,
            app=app,
            client=client,
            admin_id=admin_id,
            request=request,
            http_evidence=http_evidence,
            empty_start=empty_start,
        )
        assert_contract_evidence(http_evidence)
    engine.dispose()


@pytest.fixture
def create_account(runtime):
    def create(username="employee", kind="employee", **contacts):
        response = runtime.request(
            "POST",
            "/api/v1/admin/accounts",
            {
                "username": username,
                "account_kind": kind,
                "temporary_password": "test-private-password",
                **contacts,
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["resource"]

    return create


@pytest.fixture
def create_department(runtime):
    def create(name="部门 A", parent_id=None):
        response = runtime.request(
            "POST",
            "/api/v1/admin/departments",
            {
                "name": name,
                "parent_id": parent_id,
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["resource"]

    return create


@pytest.fixture
def postgres_runtime(tmp_path):
    source = os.environ.get("RESTART_TEST_POSTGRES_URL")
    if not source:
        pytest.skip(
            "Set RESTART_TEST_POSTGRES_URL to an explicitly isolated PostgreSQL test database."
        )
    url = make_url(source)
    if not url.database or not url.database.startswith("rag_restart_test"):
        pytest.fail("Refusing a PostgreSQL integration target outside rag_restart_test*.")
    schema = "restart_test_" + uuid4().hex
    admin = create_engine(url, hide_parameters=True)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    settings = RestartSettings(
        _env_file=None,
        environment="test",
        auth_mode="dev",
        database_name=url.database,
        database_url=url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
            hide_password=False
        ),
        instance_id="rag-restart-test-" + uuid4().hex,
        data_root=tmp_path / "postgres-objects",
        backup_keyring_file=tmp_path / "postgres-keys" / "backup.json",
        command_hmac_secret="test-only-command-signing-secret-0001",
    )
    engine = create_database(settings)
    provider = FakeIdentityProvider(settings.instance_id)
    try:
        empty_start = initialize_empty_fixture(settings, engine)
        initialize_keys(settings)
        factory = sessions(engine)
        with factory() as db:
            admin_id = bootstrap(db, settings, provider, username="admin", subject="fixture-admin")
        app = create_app(settings, engine=engine, provider=provider)
        with TestClient(app, raise_server_exceptions=False) as client:
            http_evidence = capture_http(client)

            def request(
                method, path, body=None, *, key=None, revision=None, subject="fixture-admin"
            ):
                headers = {"X-Dev-Subject": subject, "Idempotency-Key": key or str(uuid4())}
                if revision is not None:
                    headers["If-Match"] = f'"v{revision}"'
                return client.request(method, path, json=body, headers=headers)

            yield SimpleNamespace(
                settings=settings,
                engine=engine,
                factory=factory,
                provider=provider,
                app=app,
                client=client,
                admin_id=admin_id,
                request=request,
                http_evidence=http_evidence,
                empty_start=empty_start,
            )
            assert_contract_evidence(http_evidence)
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}_business" CASCADE'))
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or "restart_tests" not in str(item.path):
        return
    case_ids = [str(value) for mark in item.iter_markers("acceptance") for value in mark.args]
    metadata = {
        "case_ids": case_ids,
        "subscenario_ref": item.nodeid,
        "fixture_source_sha256": hashlib.sha256(Path(item.path).read_bytes()).hexdigest(),
        "run_source_manifest_sha256": item.config.restart_source_hash,
        "python": sys.version.split()[0],
        "dependencies": {
            name: version(name) for name in ("fastapi", "sqlalchemy", "psycopg", "alembic")
        },
        "evidence_kind": "unit_contract",
        "conclusion": report.outcome,
        "scan_evidence": "controlled outcomes/protocol peers only; no real antivirus engine",
        "file_pipeline_evidence": (
            "original files, intake and read paths; real component evidence is recorded "
            "separately; scanners and identity are controlled unless explicitly identified"
        ),
    }
    runtime = (
        item.funcargs.get("postgres_runtime")
        or item.funcargs.get("runtime")
        or item.funcargs.get("kruntime")
        or item.funcargs.get("aruntime")
        or item.funcargs.get("eruntime")
    )
    if runtime is not None:
        metadata["evidence_kind"] = runtime.engine.dialect.name + "+controlled_identity"
        metadata["database_version"] = runtime.engine.dialect.server_version_info
        if hasattr(runtime, "component_evidence"):
            metadata["component_evidence"] = runtime.component_evidence
            metadata["file_pipeline_evidence"] = runtime.component_evidence["parser"]
        metadata["http"] = runtime.http_evidence
        if hasattr(runtime, "stage_evidence"):
            metadata["empty_start"] = runtime.empty_start
            metadata["stage_steps"] = runtime.stage_evidence
        with runtime.factory() as db:
            metadata["actor_snapshots"] = [
                {
                    "id": u.id,
                    "kind": u.account_kind,
                    "status": u.status,
                    "access_revision": u.access_revision,
                    "configured_roles": [
                        {"role": r.role, "scope_kind": r.scope_kind, "scope_id": r.scope_id}
                        for r in db.scalars(
                            select(RoleAssignment).where(
                                RoleAssignment.user_id == u.id,
                                RoleAssignment.valid_to.is_(None),
                            )
                        )
                    ],
                }
                for u in db.scalars(select(User))
            ]
            metadata["operations"] = [
                {
                    "operation_id": o.id,
                    "key": o.key,
                    "request_id": o.request_id,
                    "state": o.state,
                    "phase": o.phase,
                    "safe_error": o.safe_error,
                }
                for o in db.scalars(select(Operation).order_by(Operation.created_at))
            ]
            metadata["audit_order"] = [
                {
                    "request_id": e.request_id,
                    "operation_id": e.operation_id,
                    "action": e.action,
                    "result": e.result,
                }
                for e in db.scalars(select(AuditEvent).order_by(AuditEvent.created_at))
            ]
            metadata["outbox"] = [
                {
                    "id": e.id,
                    "operation_id": e.operation_id,
                    "type": e.event_type,
                    "aggregate_revision": e.aggregate_revision,
                }
                for e in db.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))
            ]
    # Only synthetic identities and opaque command/event metadata go to JUnit.
    # No request bodies, passwords, contacts, tokens or database URLs are copied.
    value = json.dumps(metadata, ensure_ascii=False)
    item.user_properties.append(("restart_case_evidence", value))
    report.user_properties = list(item.user_properties)
