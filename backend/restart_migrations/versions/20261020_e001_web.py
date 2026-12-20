"""Account-owned web evidence and full-page provenance."""

import sqlalchemy as sa
from alembic import op

revision = "20261020_e001"
down_revision = "20261020_d001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "knowledge_chat_runs",
        sa.Column("web_choice", sa.JSON(), nullable=False, server_default='{"enabled": false}'),
    )
    with op.batch_alter_table("knowledge_chat_runs") as batch:
        batch.alter_column("web_choice", existing_type=sa.JSON(), server_default=None)
    op.create_table(
        "web_searches",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("owner_id", sa.Uuid(as_uuid=False), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "operation_id", sa.Uuid(as_uuid=False), sa.ForeignKey("operations.id"), nullable=False
        ),
        sa.Column(
            "run_id", sa.Uuid(as_uuid=False), sa.ForeignKey("knowledge_chat_runs.id"), unique=True
        ),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("safe_error", sa.String(80)),
        sa.Column("provider_ref", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_web_searches_owner_id", "web_searches", ["owner_id"])
    op.create_table(
        "web_results",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column(
            "search_id", sa.Uuid(as_uuid=False), sa.ForeignKey("web_searches.id"), nullable=False
        ),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("url", sa.String(8192), nullable=False),
        sa.Column("snippet", sa.Text(), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "web_captures",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("owner_id", sa.Uuid(as_uuid=False), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "operation_id", sa.Uuid(as_uuid=False), sa.ForeignKey("operations.id"), nullable=False
        ),
        sa.Column("result_id", sa.Uuid(as_uuid=False), sa.ForeignKey("web_results.id")),
        sa.Column("document_id", sa.Uuid(as_uuid=False), sa.ForeignKey("documents.id")),
        sa.Column("candidate_id", sa.Uuid(as_uuid=False), sa.ForeignKey("version_candidates.id")),
        sa.Column("source_url", sa.String(8192)),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("safe_error", sa.String(80)),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("knowledge_citations") as batch:
        batch.add_column(sa.Column("web_result_id", sa.Uuid(as_uuid=False)))
        batch.create_foreign_key(
            "fk_restart_citation_web", "web_results", ["web_result_id"], ["id"]
        )
        batch.drop_constraint("ck_restart_citation_kind", type_="check")
        batch.create_check_constraint(
            "ck_restart_citation_kind",
            "(web_result_id IS NOT NULL AND record_snapshot_id IS NULL AND document_id IS NULL "
            "AND version_id IS NULL AND chunk_id IS NULL) OR "
            "(web_result_id IS NULL AND record_snapshot_id IS NOT NULL AND document_id IS NULL "
            "AND version_id IS NULL AND chunk_id IS NULL) OR "
            "(web_result_id IS NULL AND record_snapshot_id IS NULL "
            "AND document_id IS NOT NULL AND version_id IS NOT NULL)",
        )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE FUNCTION restart_web_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN IF NEW.id=OLD.id AND NEW.search_id=OLD.search_id "
            "AND NEW.retrieved_at=OLD.retrieved_at AND NEW.title='' "
            "AND NEW.url='' AND NEW.snippet='' AND EXISTS "
            "(SELECT 1 FROM web_searches WHERE id=OLD.search_id AND state='cleared') "
            "THEN RETURN NEW; END IF; "
            "RAISE EXCEPTION 'Immutable web evidence' USING ERRCODE='23514'; END $$"
        )
        op.execute(
            "CREATE TRIGGER restart_web_immutable BEFORE UPDATE ON web_results "
            "FOR EACH ROW EXECUTE FUNCTION restart_web_immutable()"
        )
    else:
        op.execute(
            "CREATE TRIGGER restart_web_immutable BEFORE UPDATE ON web_results "
            "WHEN NOT (NEW.id=OLD.id AND NEW.search_id=OLD.search_id "
            "AND NEW.retrieved_at=OLD.retrieved_at AND NEW.title='' "
            "AND NEW.url='' AND NEW.snippet='' AND EXISTS "
            "(SELECT 1 FROM web_searches WHERE id=OLD.search_id AND state='cleared')) "
            "BEGIN SELECT RAISE(ABORT, 'Immutable web evidence'); END"
        )


def downgrade():
    raise RuntimeError("Restart migrations are forward-only.")
