from uuid import uuid4

import pytest
import test_audit_retention as cases
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from test_postgres import assert_current_application_tables, parallel

from app.restart.config import ROOT
from app.restart.database import create_database, verify_database


@pytest.mark.acceptance(
    "L01", "L02", "L03", "L04", "L06", "L07", "OPS02", "OPS03", "OPS04", "INV03", "INV10", "API02"
)
@pytest.mark.parametrize(
    "scenario", [value for name, value in vars(cases).items() if name.startswith("test_")]
)
def test_native_audit_and_retention(postgres_runtime, scenario):
    scenario(postgres_runtime)


@pytest.mark.acceptance("L07", "OPS04", "API01")
def test_competing_retention_updates_and_cleanup_retries(postgres_runtime):
    r = postgres_runtime
    cases.security_row(r, age=40)
    result = parallel(r, lambda i: r.request("PUT", cases.policy_path, {"days": 7 + i}, revision=1))
    assert sorted(v.status_code for v in result) == [200, 409]
    success = next(v.json() for v in result if v.status_code == 200)
    assert success["cleanup"]["deleted_count"] == 1
    identity = success["cleanup"]["id"]
    retries = parallel(
        r, lambda _: r.request("POST", f"/api/v1/admin/security-cleanups/{identity}/retry", {})
    )
    assert all(v.status_code == 200 for v in retries)
    assert all(v.json()["cleanup"]["attempt"] == 1 for v in retries)


@pytest.mark.acceptance("BOOT01", "L04", "L07", "API02")
def test_b009_upgrade_preserves_events_without_inventing_scope_or_ip(postgres_runtime):
    r = postgres_runtime
    schema = "restart_audit_upgrade_" + uuid4().hex
    with r.engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = r.engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(url.render_as_string(hide_password=False)),
            "instance_id": r.settings.instance_id + "-audit-upgrade",
        }
    )
    engine = create_database(settings)
    config = Config(str(ROOT / "alembic.restart.ini"))
    config.attributes.update(restart_settings=settings, restart_engine=engine)
    identity = str(uuid4())
    try:
        command.upgrade(config, "20261019_b009")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO governance_events "
                    "(id,actor_kind,action,resource_ref,request_id,result,created_at) "
                    "VALUES (:id,'system','account.test','account',"
                    ":request,'applied',CURRENT_TIMESTAMP)"
                ),
                {"id": identity, "request": str(uuid4())},
            )
        command.upgrade(config, "head")
        verify_database(engine, settings.instance_id)
        command.check(config)
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT category,subjects,safe_details FROM governance_events WHERE id=:id"),
                {"id": identity},
            ).one()
            assert tuple(row) == ("operations", [], {})
            assert conn.scalar(text("SELECT days FROM security_retention_policies")) == 30
            assert conn.scalar(text("SELECT count(*) FROM security_log_view_grants")) == 0
            assert conn.scalar(text("SELECT count(*) FROM visitor_security_events")) == 0
        assert_current_application_tables(engine)
    finally:
        engine.dispose()
        with r.engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE'))
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
