"""Version-bound manual activation and explicit safety recovery."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b008"
down_revision = "20261019_b007"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("version_safety_states") as batch:
        batch.add_column(sa.Column("latest_receipt_id", sa.Uuid(as_uuid=False), nullable=True))
        batch.create_foreign_key(
            "fk_restart_latest_receipt", "scan_receipts", ["latest_receipt_id"], ["id"]
        )
    with op.batch_alter_table("file_tasks") as batch:
        batch.add_column(sa.Column("safety_revision", sa.Integer(), nullable=True))
    with op.batch_alter_table("version_candidates") as batch:
        batch.add_column(sa.Column("generation_id", sa.Uuid(as_uuid=False), nullable=True))
        batch.create_foreign_key(
            "fk_restart_candidate_generation",
            "index_generations",
            ["generation_id", "version_id"],
            ["id", "version_id"],
        )
    with op.batch_alter_table("approval_requests") as batch:
        batch.add_column(sa.Column("candidate_id", sa.Uuid(as_uuid=False), nullable=True))
        batch.add_column(sa.Column("generation_id", sa.Uuid(as_uuid=False), nullable=True))
        batch.add_column(sa.Column("scan_receipt_id", sa.Uuid(as_uuid=False), nullable=True))
        batch.create_foreign_key(
            "fk_restart_approval_candidate",
            "version_candidates",
            ["candidate_id", "document_id"],
            ["id", "document_id"],
        )
        batch.create_foreign_key(
            "fk_restart_approval_generation",
            "index_generations",
            ["generation_id", "version_id"],
            ["id", "version_id"],
        )
        batch.create_foreign_key(
            "fk_restart_approval_scan", "scan_receipts", ["scan_receipt_id"], ["id"]
        )
        batch.drop_constraint("ck_restart_approval_action", type_="check")
        batch.create_check_constraint(
            "ck_restart_approval_action",
            "action IN ('open_scope','activate_version','restore_version_safety')",
        )
    with op.batch_alter_table("approval_targets") as batch:
        batch.drop_constraint("ck_restart_approval_target", type_="check")
        batch.create_check_constraint(
            "ck_restart_approval_target",
            "(target_kind IN ('department','customer_unit','customer_account','document') "
            "AND target_id IS NOT NULL) OR "
            "(target_kind IN ('company','public') AND target_id IS NULL)",
        )
    # Preserve accepted facts; old shared 'ready' candidates without a bound generation must
    # be explicitly reprocessed, never assigned a fabricated artifact by migration.
    op.execute("""UPDATE version_candidates SET generation_id =
        (SELECT current_generation_id FROM documents d WHERE d.id = document_id
         AND d.current_version_id = version_candidates.version_id)
        WHERE state = 'activated'""")
    op.execute("""UPDATE version_safety_states SET latest_receipt_id =
        (SELECT r.id FROM scan_receipts r JOIN document_versions v ON v.object_id = r.object_id
         WHERE v.id = version_id ORDER BY r.scanned_at DESC, r.id DESC LIMIT 1)""")
    if op.get_bind().dialect.name == "sqlite":
        op.create_index(
            "uq_restart_approval_target",
            "approval_targets",
            ["request_id", "target_kind", sa.text("coalesce(CAST(target_id AS VARCHAR), '')")],
            unique=True,
        )


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")
