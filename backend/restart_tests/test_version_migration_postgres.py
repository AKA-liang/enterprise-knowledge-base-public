from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.restart.config import ROOT
from app.restart.database import create_database, verify_database
from app.restart.models import (
    ApprovalRequest,
    ApprovalTarget,
    Document,
    DocumentVersion,
    FileObject,
    IndexGeneration,
    ScanReceipt,
    User,
    VersionCandidate,
    VersionSafetyState,
)


@pytest.mark.acceptance("BOOT01", "INV01", "INV03")
def test_native_upgrade_preserves_b007_accepted_versions_and_pending_requests(postgres_runtime):
    r = postgres_runtime
    schema = "restart_upgrade_" + uuid4().hex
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
        command.upgrade(config, "20261019_b007")
        with Session(engine, expire_on_commit=False) as db:
            user = User(
                username="migration-fixture",
                login_key="migration-fixture",
                account_kind="employee",
                display_name="合成迁移主体",
                status="active",
                idp_subject="migration-fixture",
            )
            db.add(user)
            db.flush()
            doc = Document(
                origin_kind="manual",
                personal_owner_id=user.id,
                original_uploader_id=user.id,
                maintainer_id=user.id,
            )
            obj = FileObject(storage_ref="controlled-migration-metadata", sha256="f" * 64, size=3)
            db.add_all([doc, obj])
            db.flush()
            version = DocumentVersion(
                document_id=doc.id,
                version_number=1,
                object_id=obj.id,
                display_title="接纳原版",
                original_filename="original.txt",
                media_type="text/plain",
                created_by=user.id,
            )
            db.add(version)
            db.flush()
            generation = IndexGeneration(
                version_id=version.id, state="ready", profile_ref="controlled-fixture"
            )
            receipt = ScanReceipt(
                object_id=obj.id,
                sha256=obj.sha256,
                size=obj.size,
                engine_ref="controlled-migration",
                evidence_kind="test",
                policy_revision=1,
                result="passed",
            )
            db.add_all([generation, receipt])
            db.flush()
            doc.current_version_id, doc.current_generation_id = version.id, generation.id
            db.flush()
            candidate_id, request_id = str(uuid4()), str(uuid4())
            values = {
                "candidate": candidate_id,
                "request": request_id,
                "doc": doc.id,
                "version": version.id,
                "user": user.id,
                "receipt": receipt.id,
            }
            db.execute(
                text(
                    "INSERT INTO version_candidates "
                    "(id,document_id,version_id,origin,state,submitted_by,revision) VALUES "
                    "(CAST(:candidate AS uuid),CAST(:doc AS uuid),CAST(:version AS uuid),"
                    "'manual','activated',CAST(:user AS uuid),1)"
                ),
                values,
            )
            db.execute(
                text(
                    "INSERT INTO version_safety_states "
                    "(version_id,state,effective_receipt_id,revision) VALUES "
                    "(CAST(:version AS uuid),'passed',CAST(:receipt AS uuid),1)"
                ),
                values,
            )
            db.execute(
                text(
                    "INSERT INTO approval_requests (id,document_id,version_id,action,submitted_by,"
                    "state,revision,basis_revision,basis,created_at) VALUES "
                    "(CAST(:request AS uuid),CAST(:doc AS uuid),CAST(:version AS uuid),"
                    "'open_scope',"
                    "CAST(:user AS uuid),'pending',1,1,'{}',CURRENT_TIMESTAMP)"
                ),
                values,
            )
            db.add(
                ApprovalTarget(
                    request_id=request_id,
                    target_kind="company",
                    review_route="company",
                    state="pending",
                    basis={},
                )
            )
            db.commit()
        command.upgrade(config, "head")
        verify_database(engine, settings.instance_id)
        command.check(config)
        with Session(engine) as db:
            assert db.get(VersionCandidate, candidate_id).generation_id == generation.id
            assert db.get(VersionSafetyState, version.id).latest_receipt_id == receipt.id
            assert db.get(Document, doc.id).current_version_id == version.id
            req = db.get(ApprovalRequest, request_id)
            assert (
                req.action == "open_scope" and req.state == "pending" and req.candidate_id is None
            )
            db.add(
                ApprovalTarget(
                    request_id=request_id,
                    target_kind="company",
                    review_route="company",
                    state="pending",
                    basis={},
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
    finally:
        engine.dispose()
        with r.engine.begin() as connection:
            connection.execute(
                text(f'DROP SCHEMA IF EXISTS "{engine.restart_business_schema}" CASCADE')
            )
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
