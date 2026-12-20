from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_postgres import assert_current_application_tables

from app.restart.config import ROOT
from app.restart.database import HEAD, create_database, verify_database
from app.restart.models import Operation, ScopeChangeBatch, ScopeChangeItem, User


@pytest.mark.acceptance("BOOT01", "API02", "INV01", "INV05")
def test_native_b008_upgrade_preserves_pending_batch_action_and_has_no_fabricated_unlisting(
    postgres_runtime,
):
    r = postgres_runtime
    schema = "restart_lifecycle_upgrade_" + uuid4().hex
    with r.engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = r.engine.url.update_query_dict({"options": f"-csearch_path={schema}"})
    settings = r.settings.model_copy(
        update={
            "database_url": SecretStr(url.render_as_string(hide_password=False)),
            "instance_id": r.settings.instance_id + "-lifecycle-upgrade",
        }
    )
    engine = create_database(settings)
    config = Config(str(ROOT / "alembic.restart.ini"))
    config.attributes.update(restart_settings=settings, restart_engine=engine)
    try:
        command.upgrade(config, "20261019_b008")
        item_id, doc_id, version_id = [str(uuid4()) for _ in range(3)]
        with Session(engine) as db:
            owner = User(
                username="upgrade-owner",
                login_key="upgrade-owner",
                account_kind="employee",
                display_name="迁移合成主体",
                status="active",
                idp_subject="upgrade-owner",
            )
            db.add(owner)
            db.flush()
            operation_id = str(uuid4())
            # Build the actual historical row, without columns introduced by E.
            db.execute(
                text(
                    "INSERT INTO operations (id,actor_key,actor_user_id,method,resource_ref,"
                    "key,command_hash,action,state,phase,revision,request_id,created_at) "
                    "VALUES (:id,:actor,:owner,'POST','/api/v1/scope-change-batches',"
                    "'original-batch-key',:hash,'scope_batch.submit','pending','accepted',1,"
                    ":request,CURRENT_TIMESTAMP)"
                ),
                {
                    "id": operation_id,
                    "actor": owner.id,
                    "owner": owner.id,
                    "hash": "1" * 64,
                    "request": str(uuid4()),
                },
            )
            batch = ScopeChangeBatch(actor_id=owner.id, operation_id=operation_id)
            db.add(batch)
            db.flush()
            db.execute(
                text(
                    "INSERT INTO batch_items (id,batch_id,position,document_id,version_id,"
                    "target_kind,target_id,expected_revision,state) "
                    "VALUES (:id,:batch,0,:doc,:version,'company',NULL,7,'queued')"
                ),
                {"id": item_id, "batch": batch.id, "doc": doc_id, "version": version_id},
            )
            db.commit()
        command.upgrade(config, "head")
        verify_database(engine, settings.instance_id)
        command.check(config)
        with Session(engine) as db:
            item = db.get(ScopeChangeItem, item_id)
            assert (
                item.action,
                item.state,
                item.document_id,
                item.version_id,
                item.expected_revision,
            ) == ("open_scope", "queued", doc_id, version_id, 7)
            assert db.get(Operation, operation_id).key == "original-batch-key"
            assert db.scalar(text("SELECT count(*) FROM document_lifecycle_events")) == 0
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        assert_current_application_tables(engine)
        command.upgrade(config, "head")
        command.check(config)
    finally:
        engine.dispose()
        with r.engine.begin() as connection:
            connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE')
            )
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
