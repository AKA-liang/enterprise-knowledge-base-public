"""Current lifecycle plans, body-free purge receipts and isolated recovery state."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b011"
down_revision = "20261019_b010"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("restart_installation") as batch:
        batch.add_column(
            sa.Column("control_sequence", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("control_digest", sa.String(64)))
        batch.add_column(
            sa.Column("recovery_state", sa.String(30), nullable=False, server_default="open")
        )

    def uuid(name, **kw):
        return sa.Column(name, sa.Uuid(as_uuid=False), **kw)

    def time(name, **kw):
        return sa.Column(name, sa.DateTime(timezone=True), **kw)

    def text(name, length=30, **kw):
        return sa.Column(name, sa.String(length), **kw)

    def integer(name):
        return sa.Column(name, sa.Integer(), nullable=False)

    op.create_table(
        "personal_isolation_plans",
        uuid("id", primary_key=True),
        uuid("document_id", nullable=False),
        uuid("owner_id", nullable=False),
        uuid("status_event_id", nullable=False),
        time("effective_at", nullable=False),
        time("due_at", nullable=False),
        text("prior_lifecycle", nullable=False),
        text("state", nullable=False),
        uuid("cancelled_by_event_id"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["status_event_id"], ["account_status_events.id"]),
        sa.UniqueConstraint("document_id", "status_event_id", name="uq_restart_isolation_event"),
    )
    op.create_table(
        "maintenance_handovers",
        uuid("id", primary_key=True),
        uuid("document_id", nullable=False),
        uuid("former_maintainer_id", nullable=False),
        uuid("status_event_id", nullable=False),
        text("state", nullable=False),
        uuid("assigned_to"),
        time("created_at", nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.UniqueConstraint("document_id", "status_event_id", name="uq_restart_handover_event"),
    )
    op.create_table(
        "personal_purge_operations",
        uuid("id", primary_key=True),
        uuid("document_id", nullable=False),
        uuid("owner_id", nullable=False),
        text("trigger_kind", nullable=False),
        uuid("trigger_event_id"),
        time("effective_at", nullable=False),
        time("backup_deadline_at", nullable=False),
        integer("fact_sequence"),
        text("runtime_state", nullable=False),
        text("backup_state", nullable=False),
        integer("attempt"),
        text("safe_error", 80),
        integer("revision"),
        time("completed_at"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.UniqueConstraint("document_id", name="uq_restart_personal_purge_document"),
    )
    op.create_table(
        "personal_purge_steps",
        uuid("id", primary_key=True),
        uuid("purge_id", nullable=False),
        text("layer", nullable=False),
        uuid("resource_id", nullable=False),
        text("state", nullable=False),
        integer("attempt"),
        text("safe_error", 80),
        uuid("evidence_id"),
        time("verified_at"),
        sa.ForeignKeyConstraint(["purge_id"], ["personal_purge_operations.id"]),
        sa.UniqueConstraint("purge_id", "layer", "resource_id", name="uq_restart_purge_step"),
    )
    op.create_table(
        "managed_backups",
        uuid("id", primary_key=True),
        text("state", nullable=False),
        time("captured_at", nullable=False),
        integer("fact_sequence"),
        sa.Column("document_ids", sa.JSON(), nullable=False),
        text("digest", 64, nullable=False),
        time("retired_at"),
    )
    op.create_table(
        "purge_backup_links",
        uuid("purge_id", primary_key=True),
        uuid("backup_id", primary_key=True),
        time("deadline_at", nullable=False),
        text("state", nullable=False),
        uuid("evidence_id"),
        time("verified_at"),
        sa.ForeignKeyConstraint(["purge_id"], ["personal_purge_operations.id"]),
    )
    op.create_table(
        "recovery_runs",
        uuid("id", primary_key=True),
        uuid("backup_id", nullable=False),
        text("state", nullable=False),
        integer("fact_sequence"),
        integer("verified_sequence"),
        text("safe_error", 80),
        time("created_at", nullable=False),
        time("verified_at"),
    )

    with op.batch_alter_table("restart_installation") as batch:
        batch.create_check_constraint(
            "ck_restart_recovery_state",
            "recovery_state IN ('open','isolated_restore','facts_loaded','replaying',"
            "'verifying','ready_to_open','blocked')",
        )
        batch.create_check_constraint("ck_restart_control_sequence", "control_sequence >= 0")
    with op.batch_alter_table("personal_isolation_plans") as batch:
        batch.create_check_constraint(
            "ck_restart_isolation_state",
            "state IN ('isolated','cancelled','superseded','purge_committed','ineligible')",
        )
        batch.create_check_constraint("ck_restart_isolation_due", "due_at > effective_at")
    with op.batch_alter_table("maintenance_handovers") as batch:
        batch.create_check_constraint(
            "ck_restart_handover_state", "state IN ('pending','superseded','cancelled','assigned')"
        )
    with op.batch_alter_table("personal_purge_operations") as batch:
        batch.create_check_constraint(
            "ck_restart_purge_runtime",
            "runtime_state IN ('pending','purging','retry_wait','complete',"
            "'intervention_required')",
        )
        batch.create_check_constraint(
            "ck_restart_purge_backup",
            "backup_state IN ('unassessed','isolated_dirty','complete','overdue')",
        )
        batch.create_check_constraint(
            "ck_restart_purge_trigger", "trigger_kind IN ('owner_request','isolation_expired')"
        )
        batch.create_check_constraint(
            "ck_restart_purge_deadline", "backup_deadline_at > effective_at"
        )
        batch.create_check_constraint(
            "ck_restart_purge_sequence", "fact_sequence > 0 AND attempt >= 0 AND revision >= 1"
        )
    with op.batch_alter_table("personal_purge_steps") as batch:
        batch.create_check_constraint(
            "ck_restart_purge_step_state", "state IN ('pending','complete','retry_wait')"
        )
        batch.create_check_constraint(
            "ck_restart_purge_layer", "layer IN ('originals','intake','metadata')"
        )
        batch.create_check_constraint("ck_restart_purge_step_attempt", "attempt >= 0")
    with op.batch_alter_table("managed_backups") as batch:
        batch.create_check_constraint(
            "ck_restart_backup_state",
            "state IN ('creating','available','isolated_dirty','retired')",
        )
        batch.create_check_constraint("ck_restart_backup_sequence", "fact_sequence >= 0")
    with op.batch_alter_table("purge_backup_links") as batch:
        batch.create_check_constraint(
            "ck_restart_purge_link_state", "state IN ('isolated_dirty','retired')"
        )
    with op.batch_alter_table("recovery_runs") as batch:
        batch.create_check_constraint(
            "ck_restart_recovery_run_state",
            "state IN ('isolated_restore','facts_loaded','replaying','verifying',"
            "'ready_to_open','open','blocked')",
        )
        batch.create_check_constraint(
            "ck_restart_recovery_sequences", "fact_sequence >= 0 AND verified_sequence >= 0"
        )
    install_purge_guard(op.get_bind().dialect.name == "postgresql")


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")


def install_purge_guard(postgres):
    # Ordinary versions stay immutable. Only irreversible purge may scrub their
    # source identifier together with every original/name reference.
    if postgres:
        op.execute("""CREATE OR REPLACE FUNCTION restart_version_immutable() RETURNS trigger AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Immutable version'; END IF;
          IF NEW IS DISTINCT FROM OLD AND NOT (
            EXISTS (SELECT 1 FROM documents WHERE id=OLD.document_id AND lifecycle IN
('purging','purged'))
            AND NEW.id=OLD.id AND NEW.document_id=OLD.document_id
            AND NEW.version_number=OLD.version_number
            AND NEW.media_type=OLD.media_type AND NEW.created_at=OLD.created_at
            AND NEW.created_by IS NOT DISTINCT FROM OLD.created_by
            AND NEW.source_version_key IS NULL AND NEW.object_id IS NULL
            AND NEW.display_title IS NULL AND NEW.original_filename IS NULL
          ) THEN RAISE EXCEPTION 'Immutable version'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
    else:
        op.execute("DROP TRIGGER restart_version_guard")
        op.execute("""CREATE TRIGGER restart_version_guard BEFORE UPDATE ON document_versions
        WHEN (NEW.id IS NOT OLD.id OR NEW.document_id IS NOT OLD.document_id
          OR NEW.version_number IS NOT OLD.version_number OR NEW.media_type IS NOT OLD.media_type
          OR NEW.created_at IS NOT OLD.created_at OR NEW.created_by IS NOT OLD.created_by
          OR ((NEW.object_id IS NOT OLD.object_id OR NEW.display_title IS NOT OLD.display_title
            OR NEW.original_filename IS NOT OLD.original_filename OR NEW.source_version_key IS NOT
OLD.source_version_key)
            AND NOT (EXISTS (SELECT 1 FROM documents WHERE id=OLD.document_id AND lifecycle IN
('purging','purged'))
              AND NEW.object_id IS NULL AND NEW.display_title IS NULL
              AND NEW.original_filename IS NULL AND NEW.source_version_key IS NULL)))
        BEGIN SELECT RAISE(ABORT, 'Immutable version'); END""")
