"""File intake scan and processing"""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b006"
down_revision = "20261019_b005"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("version_candidates") as batch:
        batch.create_unique_constraint("uq_restart_candidate_document", ["id", "document_id"])
    op.drop_index("uq_restart_manual_candidate", table_name="version_candidates")
    predicate = sa.text(
        "origin = 'manual' AND state IN "
        "('uploading','scanning','processing','ready','pending_review','failed','blocked')"
    )
    op.create_index(
        "uq_restart_manual_candidate",
        "version_candidates",
        ["document_id"],
        unique=True,
        postgresql_where=predicate,
        sqlite_where=predicate,
    )
    op.create_table(
        "content_grants",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("visitor_session_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("purpose", sa.String(length=20), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(actor_user_id IS NULL) != (visitor_session_id IS NULL)",
            name="ck_restart_content_actor",
        ),
        sa.CheckConstraint(
            "purpose IN ('preview','download','trace')", name="ck_restart_content_purpose"
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_content_version",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "file_tasks",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("candidate_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("operation_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("phase", sa.String(length=30), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("token", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "phase IN ('scan','processing','cleanup')", name="ck_restart_file_task_phase"
        ),
        sa.CheckConstraint(
            "state IN ('queued','running','complete','cancelled')",
            name="ck_restart_file_task_state",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["version_candidates.id"],
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "intake_attempts",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("candidate_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("object_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("uploaded_by", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("filename", sa.String(length=255), nullable=True),
        sa.Column("media_type", sa.String(length=128), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("part_bytes", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("cleanup_state", sa.String(length=30), nullable=False),
        sa.Column("safe_error", sa.String(length=80), nullable=True),
        sa.CheckConstraint("size > 0 AND part_bytes > 0", name="ck_restart_intake_size"),
        sa.UniqueConstraint("object_id", name="uq_restart_intake_object"),
        sa.CheckConstraint(
            "cleanup_state IN ('not_needed','pending','retry_wait','complete')",
            name="ck_restart_intake_cleanup",
        ),
        sa.CheckConstraint(
            "state IN ('uploading','scanning','accepted','rejected','withdrawn')",
            name="ck_restart_intake_state",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id", "document_id"],
            ["version_candidates.id", "version_candidates.document_id"],
            name="fk_restart_intake_candidate",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["version_candidates.id"],
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["object_id"],
            ["file_objects.id"],
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("candidate_id"),
    )
    op.create_table(
        "processing_runs",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("task_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("parser_profile", sa.String(length=128), nullable=False),
        sa.Column("evidence_kind", sa.String(length=30), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "state IN ('queued','running','ready','limited','failed','cancelled')",
            name="ck_restart_processing_state",
        ),
        sa.CheckConstraint(
            "evidence_kind IN ('test','real','unavailable')", name="ck_restart_processing_evidence"
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["file_tasks.id"],
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", "attempt", name="uq_restart_processing_attempt"),
    )
    op.create_table(
        "upload_parts",
        sa.Column("intake_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.CheckConstraint("number > 0 AND size > 0", name="ck_restart_upload_part"),
        sa.ForeignKeyConstraint(
            ["intake_id"],
            ["intake_attempts.id"],
        ),
        sa.PrimaryKeyConstraint("intake_id", "number"),
    )


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")
