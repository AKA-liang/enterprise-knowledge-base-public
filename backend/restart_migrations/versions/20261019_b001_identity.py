"""Independent accounts, direct department membership and compatible roles."""

import sqlalchemy as sa
from alembic import op

revision = "20261019_b001"
down_revision = "20261019_b000"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account_kind", sa.String(20), nullable=False),
        sa.Column("username", sa.String(128), nullable=False),
        sa.Column("login_key", sa.String(128), nullable=False, unique=True),
        sa.Column("idp_subject", sa.String(255), unique=True),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("email", sa.String(320)),
        sa.Column("phone", sa.String(64)),
        sa.Column("access_revision", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_operation_id", sa.Uuid()),
        sa.Column("identity_operation_id", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id", "account_kind", name="uq_restart_user_kind"),
        sa.CheckConstraint(
            "account_kind IN ('employee', 'customer')", name="ck_restart_account_kind"
        ),
        sa.CheckConstraint(
            "status IN ('pending_identity', 'active', 'disabled', 'offboarded')",
            name="ck_restart_account_status",
        ),
        sa.CheckConstraint(
            "status = 'pending_identity' OR idp_subject IS NOT NULL",
            name="ck_restart_bound_identity",
        ),
    )
    op.create_table(
        "departments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("parent_id", sa.Uuid(), sa.ForeignKey("departments.id")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "parent_id IS NULL OR parent_id != id", name="ck_restart_department_parent"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'inactive', 'archived')", name="ck_restart_dept_status"
        ),
    )
    op.create_table(
        "department_memberships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_kind", sa.String(20), nullable=False),
        sa.Column("department_id", sa.Uuid(), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["user_id", "account_kind"],
            ["users.id", "users.account_kind"],
            name="fk_restart_membership_employee",
        ),
        sa.CheckConstraint("account_kind = 'employee'", name="ck_restart_membership_employee"),
    )
    op.create_index(
        "uq_restart_current_membership",
        "department_memberships",
        ["user_id", "department_id"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
        sqlite_where=sa.text("valid_to IS NULL"),
    )
    op.create_table(
        "role_assignments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_kind", sa.String(20), nullable=False),
        sa.Column("role", sa.String(40), nullable=False),
        sa.Column("scope_kind", sa.String(20), nullable=False),
        sa.Column("scope_id", sa.Uuid(), sa.ForeignKey("departments.id")),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["user_id", "account_kind"],
            ["users.id", "users.account_kind"],
            name="fk_restart_role_employee",
        ),
        sa.CheckConstraint("account_kind = 'employee'", name="ck_restart_role_employee"),
        sa.CheckConstraint(
            "(role IN ('system_admin', 'company_knowledge_admin') AND scope_kind = 'company' "
            "AND scope_id IS NULL) OR (role = 'department_knowledge_admin' "
            "AND scope_kind = 'department' AND scope_id IS NOT NULL)",
            name="ck_restart_role_scope",
        ),
    )
    op.create_index(
        "uq_restart_current_role",
        "role_assignments",
        ["user_id", "role", "scope_kind", sa.text("coalesce(CAST(scope_id AS VARCHAR), '')")],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
        sqlite_where=sa.text("valid_to IS NULL"),
    )
    op.create_table(
        "account_status_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("operation_id", sa.Uuid(), unique=True, nullable=False),
    )


def downgrade():
    for table in (
        "account_status_events",
        "role_assignments",
        "department_memberships",
        "departments",
        "users",
    ):
        op.drop_table(table)
