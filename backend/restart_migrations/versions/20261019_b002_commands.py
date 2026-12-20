"""Durable commands, no-body audit and transactional projection delivery."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b002"
down_revision = "20261019_b001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_key", sa.String(100), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), sa.ForeignKey("users.id")),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("resource_ref", sa.String(240), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("target_id", sa.Uuid()),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("phase", sa.String(40), nullable=False),
        sa.Column("safe_error", sa.String(80)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "actor_key", "method", "resource_ref", "key", name="uq_restart_command"
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'applied', 'pending_reconciliation', 'failed')",
            name="ck_restart_operation_state",
        ),
    )
    op.create_table(
        "governance_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_kind", sa.String(20), nullable=False),
        sa.Column("actor_user_id", sa.Uuid()),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("resource_ref", sa.String(240), nullable=False),
        sa.Column("target_id", sa.Uuid()),
        sa.Column("operation_id", sa.Uuid()),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("result", sa.String(30), nullable=False),
        sa.Column("safe_error", sa.String(80)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("aggregate_kind", sa.String(40), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_revision", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(80), nullable=False),
        sa.Column("operation_id", sa.Uuid(), sa.ForeignKey("operations.id"), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "event_consumer_receipts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("consumer", sa.String(80), nullable=False),
        sa.Column("event_id", sa.Uuid(), sa.ForeignKey("outbox_events.id"), nullable=False),
        sa.Column("result", sa.String(30), nullable=False),
        sa.UniqueConstraint("consumer", "event_id", name="uq_restart_event_receipt"),
    )
    op.create_table(
        "projection_offsets",
        sa.Column("consumer", sa.String(80), primary_key=True),
        sa.Column("aggregate_kind", sa.String(40), primary_key=True),
        sa.Column("aggregate_id", sa.Uuid(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade():
    for table in (
        "projection_offsets",
        "event_consumer_receipts",
        "outbox_events",
        "governance_events",
        "operations",
    ):
        op.drop_table(table)
