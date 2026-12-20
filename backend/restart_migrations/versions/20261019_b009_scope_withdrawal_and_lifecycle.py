"""Retained unlisting facts and explicit, independently reviewed scope recovery."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b009"
down_revision = "20261019_b008"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("approval_requests") as batch:
        batch.drop_constraint("ck_restart_approval_action", type_="check")
        batch.create_check_constraint(
            "ck_restart_approval_action",
            "action IN ('open_scope','activate_version','restore_version_safety',"
            "'revoke_scope','unlist','restore')",
        )
    with op.batch_alter_table("batch_items") as batch:
        batch.add_column(
            sa.Column("action", sa.String(30), nullable=False, server_default="open_scope")
        )
        batch.create_check_constraint(
            "ck_restart_batch_item_action", "action IN ('open_scope','revoke_scope','restore')"
        )
    with op.batch_alter_table("batch_items") as batch:
        batch.alter_column("action", existing_type=sa.String(30), server_default=None)
    op.create_table(
        "document_lifecycle_events",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(30), nullable=False),
        sa.Column("before_scopes", sa.JSON(), nullable=False),
        sa.Column("after_scopes", sa.JSON(), nullable=False),
        sa.Column("review_route", sa.String(30), nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("unlist_event_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("operation_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_lifecycle_version",
        ),
        sa.ForeignKeyConstraint(["department_id"], ["departments.id"]),
        sa.ForeignKeyConstraint(["unlist_event_id"], ["document_lifecycle_events.id"]),
        sa.ForeignKeyConstraint(["approval_request_id"], ["approval_requests.id"]),
        sa.ForeignKeyConstraint(["operation_id"], ["operations.id"]),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"]),
        sa.UniqueConstraint(
            "document_id", "document_revision", name="uq_restart_lifecycle_revision"
        ),
        sa.CheckConstraint("action IN ('unlist','restore')", name="ck_restart_lifecycle_action"),
        sa.CheckConstraint(
            "(review_route = 'department' AND department_id IS NOT NULL) OR "
            "(review_route = 'company' AND department_id IS NULL)",
            name="ck_restart_lifecycle_route",
        ),
    )


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")
