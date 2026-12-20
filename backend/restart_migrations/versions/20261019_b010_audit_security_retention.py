"""Body-free audit projections and independently retained visitor security data."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b010"
down_revision = "20261019_b009"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("governance_events") as batch:
        batch.add_column(
            sa.Column("category", sa.String(30), nullable=False, server_default="operations")
        )
        batch.add_column(sa.Column("subjects", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("safe_details", sa.JSON(), nullable=False, server_default="{}"))
    op.create_table(
        "security_log_view_grants",
        sa.Column("user_id", sa.Uuid(as_uuid=False), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("granted_by", sa.Uuid(as_uuid=False)),
        sa.Column("valid_from", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revision", sa.Integer(), nullable=False),
    )
    op.create_table(
        "visitor_security_events",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ip_address", sa.String(45)),
        sa.Column("visitor_session_id", sa.Uuid(as_uuid=False)),
        sa.Column("request_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("resource_ref", sa.String(240), nullable=False),
        sa.Column("resource_id", sa.Uuid(as_uuid=False)),
        sa.Column("result", sa.String(30), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_visitor_security_events_created_at", "visitor_security_events", ["created_at"]
    )
    op.create_table(
        "security_retention_policies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Uuid(as_uuid=False)),
        sa.CheckConstraint("id = 1 AND days > 0", name="ck_restart_security_retention"),
    )
    op.execute(
        sa.text(
            "INSERT INTO security_retention_policies (id,days,revision,updated_at) "
            "VALUES (1,30,1,CURRENT_TIMESTAMP)"
        )
    )
    op.create_table(
        "security_cleanup_operations",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("deleted_count", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("safe_error", sa.String(80)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "state IN ('queued','complete','retry')", name="ck_restart_security_cleanup"
        ),
    )


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")
