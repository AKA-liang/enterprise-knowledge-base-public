"""Customer visitor and document foundations"""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b005"
down_revision = "20261019_b002"
branch_labels = None
depends_on = None


def upgrade():
    postgres = op.get_bind().dialect.name == "postgresql"
    op.add_column(
        "governance_events", sa.Column("visitor_session_id", sa.Uuid(as_uuid=False), nullable=True)
    )
    op.create_table(
        "customer_units",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "status IN ('active', 'inactive', 'archived')", name="ck_restart_unit_status"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "file_objects",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("storage_ref", sa.String(length=512), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("admission_state", sa.String(length=30), nullable=False),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("size >= 0", name="ck_restart_object_size"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "public_rate_buckets",
        sa.Column("bucket_key", sa.String(length=100), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("downloads", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("bucket_key"),
    )
    op.create_table(
        "visitor_sessions",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_digest"),
    )
    op.create_table(
        "customer_membership_requests",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("customer_user_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("account_kind", sa.String(length=20), nullable=False),
        sa.Column("requested_unit_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("requested_unit_name", sa.String(length=128), nullable=True),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("safe_reason", sa.String(length=80), nullable=True),
        sa.Column("decision_actor", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("account_kind = 'customer'", name="ck_restart_request_customer"),
        sa.CheckConstraint(
            "state IN ('pending','approved','rejected','withdrawn','invalidated')",
            name="ck_restart_request_state",
        ),
        sa.CheckConstraint(
            "(requested_unit_id IS NULL) != (requested_unit_name IS NULL)",
            name="ck_restart_request_target",
        ),
        sa.ForeignKeyConstraint(
            ["customer_user_id", "account_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.ForeignKeyConstraint(
            ["decision_actor"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["requested_unit_id"],
            ["customer_units.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "customer_user_id", name="uq_restart_request_customer"),
    )
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("origin_kind", sa.String(length=20), nullable=False),
        sa.Column("employee_kind", sa.String(length=20), nullable=False),
        sa.Column("personal_owner_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("original_uploader_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("maintainer_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("lifecycle", sa.String(length=30), nullable=False),
        sa.Column("current_version_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("current_generation_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("first_shared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("authorization_revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("employee_kind = 'employee'", name="ck_restart_document_employee"),
        sa.CheckConstraint(
            "lifecycle IN ('available','unlisted','private_isolated','purging','purged')",
            name="ck_restart_document_lifecycle",
        ),
        sa.CheckConstraint(
            "origin_kind IN ('manual','oa','project','website','web_saved')",
            name="ck_restart_document_origin",
        ),
        sa.CheckConstraint(
            "current_generation_id IS NULL OR current_version_id IS NOT NULL",
            name="ck_restart_generation_version",
        ),
        sa.ForeignKeyConstraint(
            ["current_generation_id", "current_version_id"],
            ["index_generations.id", "index_generations.version_id"],
            name="fk_restart_effective_generation",
            use_alter=postgres,
        ),
        sa.ForeignKeyConstraint(
            ["current_version_id", "id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_effective_version",
            use_alter=postgres,
        ),
        sa.ForeignKeyConstraint(
            ["maintainer_id", "employee_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.ForeignKeyConstraint(
            ["original_uploader_id", "employee_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.ForeignKeyConstraint(
            ["personal_owner_id", "employee_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "public_request_leases",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["visitor_sessions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "scan_receipts",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("object_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("engine_ref", sa.String(length=128), nullable=False),
        sa.Column("evidence_kind", sa.String(length=30), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("result", sa.String(length=20), nullable=False),
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "result IN ('passed','infected','unknown','failed')", name="ck_restart_scan_result"
        ),
        sa.ForeignKeyConstraint(
            ["object_id"],
            ["file_objects.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "customer_memberships",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("customer_user_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("account_kind", sa.String(length=20), nullable=False),
        sa.Column("unit_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("approved_request_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("account_kind = 'customer'", name="ck_restart_membership_customer"),
        sa.ForeignKeyConstraint(
            ["approved_request_id", "customer_user_id"],
            ["customer_membership_requests.id", "customer_membership_requests.customer_user_id"],
        ),
        sa.ForeignKeyConstraint(
            ["customer_user_id", "account_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"],
            ["customer_units.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_restart_current_customer_unit",
        "customer_memberships",
        ["customer_user_id"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
        sqlite_where=sa.text("valid_to IS NULL"),
    )
    op.create_table(
        "document_grants",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("target_kind", sa.String(length=30), nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("customer_unit_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("customer_user_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("customer_kind", sa.String(length=20), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("activation_request_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "(target_kind = 'department' AND department_id IS NOT NULL AND customer_unit_id"
            " IS NULL AND customer_user_id IS NULL) OR (target_kind = 'customer_unit' AND "
            "department_id IS NULL AND customer_unit_id IS NOT NULL AND customer_user_id IS"
            " NULL) OR (target_kind = 'customer_account' AND department_id IS NULL AND "
            "customer_unit_id IS NULL AND customer_user_id IS NOT NULL) OR (target_kind IN "
            "('company','public') AND department_id IS NULL AND customer_unit_id IS NULL "
            "AND customer_user_id IS NULL)",
            name="ck_restart_grant_target",
        ),
        sa.CheckConstraint("customer_kind = 'customer'", name="ck_restart_grant_customer"),
        sa.CheckConstraint(
            "state IN ('active','revoked','suspended_unlisted')", name="ck_restart_grant_state"
        ),
        sa.ForeignKeyConstraint(
            ["customer_unit_id"],
            ["customer_units.id"],
        ),
        sa.ForeignKeyConstraint(
            ["customer_user_id", "customer_kind"],
            ["users.id", "users.account_kind"],
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "document_versions",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("object_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("display_title", sa.String(length=512), nullable=True),
        sa.Column("original_filename", sa.String(length=512), nullable=True),
        sa.Column("media_type", sa.String(length=128), nullable=False),
        sa.Column("source_version_key", sa.String(length=255), nullable=True),
        sa.Column("created_by", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version_number > 0", name="ck_restart_version_number"),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["object_id"],
            ["file_objects.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "version_number", name="uq_restart_version_number"),
        sa.UniqueConstraint("id", "document_id", name="uq_restart_version_document"),
        sa.UniqueConstraint("object_id"),
    )
    op.create_table(
        "processing_policies",
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("external_processing_forbidden", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("changed_by", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["changed_by"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.PrimaryKeyConstraint("document_id"),
    )
    op.create_table(
        "index_generations",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("profile_ref", sa.String(length=128), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("manifest_ref", sa.String(length=512), nullable=True),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "version_id", name="uq_restart_generation_version"),
    )
    op.create_table(
        "redacted_document_links",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("source_document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("basis_version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("redacted_document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("created_by", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("reviewed_event_ref", sa.Uuid(as_uuid=False), nullable=True),
        sa.CheckConstraint(
            "source_document_id != redacted_document_id", name="ck_restart_redacted_independent"
        ),
        sa.ForeignKeyConstraint(
            ["basis_version_id", "source_document_id"],
            ["document_versions.id", "document_versions.document_id"],
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["redacted_document_id"],
            ["documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["source_document_id"],
            ["documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source_document_id", "redacted_document_id", name="uq_restart_redacted_pair"
        ),
    )
    op.create_table(
        "version_candidates",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("intake_attempt_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("origin", sa.String(length=20), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("submitted_by", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_restart_manual_candidate",
        "version_candidates",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text(
            "origin = 'manual' AND state IN "
            "('uploading','scanning','processing','ready','pending_review','failed')"
        ),
        sqlite_where=sa.text(
            "origin = 'manual' AND state IN "
            "('uploading','scanning','processing','ready','pending_review','failed')"
        ),
    )
    op.create_table(
        "version_safety_states",
        sa.Column("version_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("effective_receipt_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("isolation_event_ref", sa.Uuid(as_uuid=False), nullable=True),
        sa.CheckConstraint(
            "state IN ('unknown','passed','isolated','infected','purged')",
            name="ck_restart_version_safety",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
        ),
        sa.PrimaryKeyConstraint("version_id"),
    )
    op.create_table(
        "document_review_notices",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("link_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("event_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["outbox_events.id"],
        ),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["redacted_document_links.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("link_id", "event_id", name="uq_restart_review_notice"),
    )
    if postgres:
        op.create_foreign_key(
            "fk_restart_effective_version",
            "documents",
            "document_versions",
            ["current_version_id", "id"],
            ["id", "document_id"],
        )
        op.create_foreign_key(
            "fk_restart_effective_generation",
            "documents",
            "index_generations",
            ["current_generation_id", "current_version_id"],
            ["id", "version_id"],
        )
    op.create_index(
        "uq_restart_document_target",
        "document_grants",
        [
            "document_id",
            "target_kind",
            sa.text(
                "coalesce(CAST(department_id AS VARCHAR), CAST(customer_unit_id AS "
                "VARCHAR), CAST(customer_user_id AS VARCHAR), '')"
            ),
        ],
        unique=True,
    )
    install_invariants(postgres)


def install_invariants(postgres):
    if postgres:
        op.execute("""CREATE FUNCTION restart_version_immutable() RETURNS trigger AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Immutable version'; END IF;
          IF NEW IS DISTINCT FROM OLD AND NOT (
            EXISTS (SELECT 1 FROM documents WHERE id=OLD.document_id AND lifecycle IN
('purging','purged'))
            AND NEW.id=OLD.id AND NEW.document_id=OLD.document_id AND
NEW.version_number=OLD.version_number
            AND NEW.media_type=OLD.media_type AND NEW.created_at=OLD.created_at
            AND NEW.created_by IS NOT DISTINCT FROM OLD.created_by
            AND NEW.source_version_key IS NOT DISTINCT FROM OLD.source_version_key
            AND NEW.object_id IS NULL AND NEW.display_title IS NULL AND NEW.original_filename IS
NULL
          ) THEN RAISE EXCEPTION 'Immutable version'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
        op.execute(
            "CREATE TRIGGER restart_version_guard BEFORE UPDATE OR DELETE ON "
            "document_versions FOR EACH ROW EXECUTE FUNCTION restart_version_immutable()"
        )
        op.execute("""CREATE FUNCTION restart_document_identity() RETURNS trigger AS $$
        BEGIN
          IF (OLD.first_shared_at IS NOT NULL AND NEW.first_shared_at IS DISTINCT FROM
OLD.first_shared_at)
            OR NEW.original_uploader_id IS DISTINCT FROM OLD.original_uploader_id
            OR NEW.personal_owner_id IS DISTINCT FROM OLD.personal_owner_id
            OR NEW.origin_kind IS DISTINCT FROM OLD.origin_kind
          THEN RAISE EXCEPTION 'Immutable document identity'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
        op.execute(
            "CREATE TRIGGER restart_document_guard BEFORE UPDATE ON documents FOR EACH ROW "
            "EXECUTE FUNCTION restart_document_identity()"
        )
    else:
        op.execute("""CREATE TRIGGER restart_version_guard BEFORE UPDATE ON document_versions
        WHEN (NEW.id IS NOT OLD.id OR NEW.document_id IS NOT OLD.document_id OR
NEW.version_number IS NOT OLD.version_number
          OR NEW.media_type IS NOT OLD.media_type OR NEW.created_at IS NOT OLD.created_at
          OR NEW.created_by IS NOT OLD.created_by OR NEW.source_version_key IS NOT
OLD.source_version_key
          OR ((NEW.object_id IS NOT OLD.object_id OR NEW.display_title IS NOT OLD.display_title
OR NEW.original_filename IS NOT OLD.original_filename)
            AND NOT (EXISTS (SELECT 1 FROM documents WHERE id=OLD.document_id AND lifecycle IN
('purging','purged'))
              AND NEW.object_id IS NULL AND NEW.display_title IS NULL AND NEW.original_filename
IS NULL)))
        BEGIN SELECT RAISE(ABORT, 'Immutable version'); END""")
        op.execute(
            "CREATE TRIGGER restart_version_delete BEFORE DELETE ON document_versions BEGIN"
            " SELECT RAISE(ABORT, 'Immutable version'); END"
        )
        op.execute("""CREATE TRIGGER restart_document_guard BEFORE UPDATE ON documents
        WHEN (OLD.first_shared_at IS NOT NULL AND NEW.first_shared_at IS NOT
OLD.first_shared_at)
          OR NEW.original_uploader_id IS NOT OLD.original_uploader_id OR NEW.personal_owner_id
IS NOT OLD.personal_owner_id
          OR NEW.origin_kind IS NOT OLD.origin_kind
        BEGIN SELECT RAISE(ABORT, 'Immutable document identity'); END""")


def downgrade():
    raise RuntimeError("Restart business migrations are forward-only; restore a verified backup.")
