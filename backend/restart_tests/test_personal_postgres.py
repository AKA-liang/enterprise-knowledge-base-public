from datetime import timedelta
from inspect import signature
from uuid import uuid4

import pytest
import test_personal_lifecycle as lifecycle
import test_personal_recovery as recovery
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import select, text
from test_postgres import assert_current_application_tables, parallel

from app.restart.config import ROOT
from app.restart.database import create_database, sessions
from app.restart.models import (
    Document,
    Installation,
    IsolationPlan,
    PersonalPurge,
    RecoveryRun,
    now,
)

scenarios = [
    value
    for module in (lifecycle, recovery)
    for name, value in vars(module).items()
    if name.startswith("test_") and "damage" not in signature(value).parameters
]


@pytest.mark.acceptance(
    "LIFE01",
    "LIFE02",
    "LIFE03",
    "P01",
    "P02",
    "P03",
    "P04",
    "B01",
    "B02",
    "R01",
    "R02",
    "L05",
    "OPS01",
    "INV03",
    "INV10",
)
@pytest.mark.parametrize("scenario", scenarios, ids=lambda fn: fn.__name__)
def test_native_personal_lifecycle(postgres_runtime, tmp_path, monkeypatch, scenario):
    values = {"runtime": postgres_runtime, "tmp_path": tmp_path, "monkeypatch": monkeypatch}
    scenario(**{name: values[name] for name in signature(scenario).parameters})


@pytest.mark.acceptance("BOOT01", "R01", "R02", "P04", "API02")
def test_native_postgres_snapshot_restore_replays_into_separate_schema(postgres_runtime, tmp_path):
    r = postgres_runtime
    owner = lifecycle.creator(r)("owner")
    document_id = lifecycle.activated(r, owner)["candidate"]["document_id"]
    backup_id = recovery.capture(r)
    assert lifecycle.request_purge(r, owner, document_id).status_code == 202
    schema = "restart_restore_" + uuid4().hex
    with r.engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = r.engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(url.render_as_string(hide_password=False)),
            "data_root": tmp_path / "restored-data",
            "control_root": r.settings.facts_root.parent,
            "backup_root": r.settings.backups_root.parent,
        }
    )
    engine = create_database(settings)
    try:
        identity = recovery.restore_backup(r.settings, settings, backup_id)
        factory = sessions(engine)
        recovery.replay_current(factory, settings, identity)
        with factory() as db:
            assert db.get(Document, document_id).lifecycle == "purged"
            assert db.get(RecoveryRun, identity).state == "ready_to_open"
        recovery.open_recovery(factory, settings, identity, r.provider)
        with factory() as db:
            assert db.get(Installation, 1).recovery_state == "open"
    finally:
        engine.dispose()
        with r.engine.begin() as connection:
            connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE')
            )
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.mark.acceptance("P01", "INV08", "API01")
def test_native_competing_private_purge_uses_one_durable_fact(postgres_runtime):
    r = postgres_runtime
    owner = lifecycle.creator(r)("owner")
    doc = lifecycle.seed_document(r, owner["id"])
    key = str(uuid4())
    responses = parallel(r, lambda _: lifecycle.request_purge(r, owner, doc["id"], key=key))
    assert all(response.status_code == 202 for response in responses), [v.text for v in responses]
    assert responses[0].json()["purge"]["id"] == responses[1].json()["purge"]["id"]
    with r.factory() as db:
        assert len(list(db.scalars(select(PersonalPurge)))) == 1
    assert len([f for f in recovery.FactStore(r.settings).read()[1] if f["kind"] == "purge"]) == 1


@pytest.mark.acceptance("LIFE03", "INV08", "API01")
def test_native_late_enable_competing_with_expiry_never_resurrects(postgres_runtime):
    r = postgres_runtime
    owner = lifecycle.creator(r)("owner")
    doc = lifecycle.seed_document(r, owner["id"])
    lifecycle.status(r, owner, "disable")
    with r.factory.begin() as db:
        plan = db.scalar(select(IsolationPlan))
        plan.effective_at, plan.due_at = now() - timedelta(days=91), now() - timedelta(days=1)
    parallel(
        r,
        lambda index: (
            lifecycle.status(r, owner, "enable")
            if index
            else lifecycle.purge.run_one(r.factory, r.settings)
        ),
    )
    with r.factory() as db:
        assert db.get(Document, doc["id"]).lifecycle == "purged"
        assert len(list(db.scalars(select(PersonalPurge)))) == 1


@pytest.mark.acceptance("BOOT01", "API02", "LIFE01", "P01")
def test_b010_upgrade_preserves_empty_controls_and_security_policy(postgres_runtime):
    r = postgres_runtime
    schema = "restart_b011_upgrade_" + uuid4().hex
    with r.engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = r.engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(url.render_as_string(hide_password=False)),
            "instance_id": r.settings.instance_id + "-upgrade",
        }
    )
    engine = create_database(settings)
    config = Config(str(ROOT / "alembic.restart.ini"))
    config.attributes.update(restart_settings=settings, restart_engine=engine)
    try:
        command.upgrade(config, "20261019_b010")
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE security_retention_policies SET days=17,revision=4 WHERE id=1")
            )
        from app.restart.cli import initialize

        initialize(settings, engine)
        command.check(config)
        assert_current_application_tables(engine)
        with engine.connect() as connection:
            assert connection.execute(
                select(
                    Installation.control_sequence,
                    Installation.control_digest,
                    Installation.recovery_state,
                )
            ).one() == (0, None, "open")
            assert connection.scalar(text("SELECT days FROM security_retention_policies")) == 17
            assert connection.scalar(text("SELECT count(*) FROM personal_purge_operations")) == 0
        command.upgrade(config, "head")
        command.check(config)
    finally:
        engine.dispose()
        with r.engine.begin() as connection:
            connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE')
            )
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
