"""Separate empty-start installation marker; never upgrades the legacy chain."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b000"
down_revision = None
branch_labels = ("restart",)
depends_on = None


def upgrade():
    table = op.create_table(
        "restart_installation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("instance_id", sa.String(100), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint("id = 1", name="ck_restart_single_installation"),
    )
    op.bulk_insert(
        table,
        [
            {
                "id": 1,
                "instance_id": op.get_context().config.attributes["restart_instance_id"],
                "revision": 1,
            }
        ],
    )


def downgrade():
    op.drop_table("restart_installation")
