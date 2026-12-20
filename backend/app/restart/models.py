from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.restart.expressions import UUIDAsText


def now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class Installation(Base):
    __tablename__ = "restart_installation"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_restart_single_installation"),
        CheckConstraint(
            "recovery_state IN ('open','isolated_restore','facts_loaded','replaying',"
            "'verifying','ready_to_open','blocked')",
            name="ck_restart_recovery_state",
        ),
        CheckConstraint("control_sequence >= 0", name="ck_restart_control_sequence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    instance_id: Mapped[str] = mapped_column(String(100))
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    control_sequence: Mapped[int] = mapped_column(default=0, server_default="0")
    control_digest: Mapped[str | None] = mapped_column(String(64))
    recovery_state: Mapped[str] = mapped_column(String(30), default="open", server_default="open")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("id", "account_kind", name="uq_restart_user_kind"),
        CheckConstraint("account_kind IN ('employee', 'customer')", name="ck_restart_account_kind"),
        CheckConstraint(
            "status IN ('pending_identity', 'active', 'disabled', 'offboarded')",
            name="ck_restart_account_status",
        ),
        CheckConstraint(
            "status = 'pending_identity' OR idp_subject IS NOT NULL",
            name="ck_restart_bound_identity",
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    account_kind: Mapped[str] = mapped_column(String(20))
    username: Mapped[str] = mapped_column(String(128))
    login_key: Mapped[str] = mapped_column(String(128), unique=True)
    idp_subject: Mapped[str | None] = mapped_column(String(255), unique=True)
    display_name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(30), default="pending_identity")
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(64))
    access_revision: Mapped[int] = mapped_column(default=1)
    revision: Mapped[int] = mapped_column(default=1)
    created_operation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    identity_operation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Department(Base):
    __tablename__ = "departments"
    __table_args__ = (
        CheckConstraint(
            "parent_id IS NULL OR parent_id != id", name="ck_restart_department_parent"
        ),
        CheckConstraint(
            "status IN ('active', 'inactive', 'archived')", name="ck_restart_dept_status"
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128))
    parent_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("departments.id"))
    status: Mapped[str] = mapped_column(String(20), default="active")
    revision: Mapped[int] = mapped_column(default=1)


class Membership(Base):
    __tablename__ = "department_memberships"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "account_kind"],
            ["users.id", "users.account_kind"],
            name="fk_restart_membership_employee",
        ),
        CheckConstraint("account_kind = 'employee'", name="ck_restart_membership_employee"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    account_kind: Mapped[str] = mapped_column(String(20), default="employee")
    department_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("departments.id"))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "uq_restart_current_membership",
    Membership.user_id,
    Membership.department_id,
    unique=True,
    postgresql_where=text("valid_to IS NULL"),
    sqlite_where=text("valid_to IS NULL"),
)


class RoleAssignment(Base):
    __tablename__ = "role_assignments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "account_kind"],
            ["users.id", "users.account_kind"],
            name="fk_restart_role_employee",
        ),
        CheckConstraint("account_kind = 'employee'", name="ck_restart_role_employee"),
        CheckConstraint(
            "(role IN ('system_admin', 'company_knowledge_admin') AND scope_kind = 'company' "
            "AND scope_id IS NULL) OR (role = 'department_knowledge_admin' "
            "AND scope_kind = 'department' AND scope_id IS NOT NULL)",
            name="ck_restart_role_scope",
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    account_kind: Mapped[str] = mapped_column(String(20), default="employee")
    role: Mapped[str] = mapped_column(String(40))
    scope_kind: Mapped[str] = mapped_column(String(20))
    scope_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("departments.id"))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "uq_restart_current_role",
    RoleAssignment.user_id,
    RoleAssignment.role,
    RoleAssignment.scope_kind,
    func.coalesce(UUIDAsText(RoleAssignment.scope_id), ""),
    unique=True,
    postgresql_where=text("valid_to IS NULL"),
    sqlite_where=text("valid_to IS NULL"),
)


class StatusEvent(Base):
    __tablename__ = "account_status_events"

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(20))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    actor_user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), unique=True)


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (
        UniqueConstraint("actor_key", "method", "resource_ref", "key", name="uq_restart_command"),
        CheckConstraint(
            "state IN ('pending', 'applied', 'pending_reconciliation', 'failed')",
            name="ck_restart_operation_state",
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    actor_key: Mapped[str] = mapped_column(String(100))
    caller_ref: Mapped[str | None] = mapped_column(String(200))
    actor_user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    method: Mapped[str] = mapped_column(String(10))
    resource_ref: Mapped[str] = mapped_column(String(240))
    key: Mapped[str] = mapped_column(String(128))
    command_hash: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(80))
    target_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    state: Mapped[str] = mapped_column(String(30), default="pending")
    phase: Mapped[str] = mapped_column(String(40), default="accepted")
    safe_error: Mapped[str | None] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(default=1)
    request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditEvent(Base):
    __tablename__ = "governance_events"

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    actor_kind: Mapped[str] = mapped_column(String(20))
    caller_ref: Mapped[str | None] = mapped_column(String(200))
    actor_user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    visitor_session_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    action: Mapped[str] = mapped_column(String(80))
    resource_ref: Mapped[str] = mapped_column(String(240))
    target_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    operation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    result: Mapped[str] = mapped_column(String(30))
    safe_error: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    # Only typed, body-free facts. No copied request/filter text or security IPs.
    category: Mapped[str] = mapped_column(String(30), default="operations")
    subjects: Mapped[list] = mapped_column(JSON, default=list)
    safe_details: Mapped[dict] = mapped_column(JSON, default=dict)


class SecurityLogViewGrant(Base):
    __tablename__ = "security_log_view_grants"
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("users.id"), primary_key=True
    )
    granted_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(default=1)


class SecurityEvent(Base):
    __tablename__ = "visitor_security_events"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    visitor_session_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    action: Mapped[str] = mapped_column(String(80))
    resource_ref: Mapped[str] = mapped_column(String(240))
    resource_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    result: Mapped[str] = mapped_column(String(30))
    http_status: Mapped[int] = mapped_column(Integer)


class SecurityRetentionPolicy(Base):
    __tablename__ = "security_retention_policies"
    __table_args__ = (CheckConstraint("id = 1 AND days > 0", name="ck_restart_security_retention"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    days: Mapped[int] = mapped_column(default=30)
    revision: Mapped[int] = mapped_column(default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))


class SecurityCleanup(Base):
    __tablename__ = "security_cleanup_operations"
    __table_args__ = (
        CheckConstraint(
            "state IN ('queued','complete','retry')", name="ck_restart_security_cleanup"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    policy_revision: Mapped[int] = mapped_column(Integer)
    cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(20), default="queued")
    deleted_count: Mapped[int] = mapped_column(default=0)
    attempt: Mapped[int] = mapped_column(default=0)
    safe_error: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    aggregate_kind: Mapped[str] = mapped_column(String(40))
    aggregate_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    aggregate_revision: Mapped[int] = mapped_column()
    event_type: Mapped[str] = mapped_column(String(80))
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ConsumerReceipt(Base):
    __tablename__ = "event_consumer_receipts"
    __table_args__ = (UniqueConstraint("consumer", "event_id", name="uq_restart_event_receipt"),)

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    consumer: Mapped[str] = mapped_column(String(80))
    event_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("outbox_events.id"))
    result: Mapped[str] = mapped_column(String(30))


class ProjectionOffset(Base):
    __tablename__ = "projection_offsets"

    consumer: Mapped[str] = mapped_column(String(80), primary_key=True)
    aggregate_kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    aggregate_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    revision: Mapped[int] = mapped_column(default=0)


class CustomerUnit(Base):
    __tablename__ = "customer_units"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'inactive', 'archived')", name="ck_restart_unit_status"
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(20), default="active")
    revision: Mapped[int] = mapped_column(default=1)


class CustomerMembershipRequest(Base):
    __tablename__ = "customer_membership_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["customer_user_id", "account_kind"], ["users.id", "users.account_kind"]
        ),
        CheckConstraint("account_kind = 'customer'", name="ck_restart_request_customer"),
        CheckConstraint(
            "(requested_unit_id IS NULL) != (requested_unit_name IS NULL)",
            name="ck_restart_request_target",
        ),
        CheckConstraint(
            "state IN ('pending','approved','rejected','withdrawn','invalidated')",
            name="ck_restart_request_state",
        ),
        UniqueConstraint("id", "customer_user_id", name="uq_restart_request_customer"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    customer_user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    account_kind: Mapped[str] = mapped_column(String(20), default="customer")
    requested_unit_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("customer_units.id")
    )
    requested_unit_name: Mapped[str | None] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(20), default="pending")
    safe_reason: Mapped[str | None] = mapped_column(String(80))
    decision_actor: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CustomerMembership(Base):
    __tablename__ = "customer_memberships"
    __table_args__ = (
        ForeignKeyConstraint(
            ["customer_user_id", "account_kind"], ["users.id", "users.account_kind"]
        ),
        ForeignKeyConstraint(
            ["approved_request_id", "customer_user_id"],
            ["customer_membership_requests.id", "customer_membership_requests.customer_user_id"],
        ),
        CheckConstraint("account_kind = 'customer'", name="ck_restart_membership_customer"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    customer_user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    account_kind: Mapped[str] = mapped_column(String(20), default="customer")
    unit_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("customer_units.id"))
    approved_request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "uq_restart_current_customer_unit",
    CustomerMembership.customer_user_id,
    unique=True,
    postgresql_where=text("valid_to IS NULL"),
    sqlite_where=text("valid_to IS NULL"),
)


class VisitorSession(Base):
    __tablename__ = "visitor_sessions"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PublicRateBucket(Base):
    __tablename__ = "public_rate_buckets"
    bucket_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    requests: Mapped[int] = mapped_column(default=0)
    downloads: Mapped[int] = mapped_column(default=0)


class PublicRequestLease(Base):
    __tablename__ = "public_request_leases"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    session_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("visitor_sessions.id")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FileObject(Base):
    __tablename__ = "file_objects"
    __table_args__ = (CheckConstraint("size >= 0", name="ck_restart_object_size"),)
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    storage_ref: Mapped[str | None] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    admission_state: Mapped[str] = mapped_column(String(30), default="accepted")
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "origin_kind IN ('manual','oa','project','website','web_saved')",
            name="ck_restart_document_origin",
        ),
        CheckConstraint(
            "lifecycle IN ('available','unlisted','private_isolated','purging','purged')",
            name="ck_restart_document_lifecycle",
        ),
        CheckConstraint("employee_kind = 'employee'", name="ck_restart_document_employee"),
        ForeignKeyConstraint(
            ["personal_owner_id", "employee_kind"], ["users.id", "users.account_kind"]
        ),
        ForeignKeyConstraint(
            ["original_uploader_id", "employee_kind"], ["users.id", "users.account_kind"]
        ),
        ForeignKeyConstraint(
            ["maintainer_id", "employee_kind"], ["users.id", "users.account_kind"]
        ),
        ForeignKeyConstraint(
            ["current_version_id", "id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_effective_version",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["current_generation_id", "current_version_id"],
            ["index_generations.id", "index_generations.version_id"],
            name="fk_restart_effective_generation",
            use_alter=True,
        ),
        CheckConstraint(
            "current_generation_id IS NULL OR current_version_id IS NOT NULL",
            name="ck_restart_generation_version",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    title: Mapped[str | None] = mapped_column(String(512))
    origin_kind: Mapped[str] = mapped_column(String(20))
    employee_kind: Mapped[str] = mapped_column(String(20), default="employee")
    personal_owner_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    original_uploader_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    maintainer_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    lifecycle: Mapped[str] = mapped_column(String(30), default="available")
    current_version_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    current_generation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    first_shared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(default=1)
    authorization_revision: Mapped[int] = mapped_column(default=1)


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("id", "document_id", name="uq_restart_version_document"),
        UniqueConstraint("document_id", "version_number", name="uq_restart_version_number"),
        CheckConstraint("version_number > 0", name="ck_restart_version_number"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_number: Mapped[int] = mapped_column(Integer)
    object_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("file_objects.id"), unique=True
    )
    display_title: Mapped[str | None] = mapped_column(String(512))
    original_filename: Mapped[str | None] = mapped_column(String(512))
    media_type: Mapped[str] = mapped_column(String(128))
    source_version_key: Mapped[str | None] = mapped_column(String(255))
    created_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class IndexGeneration(Base):
    __tablename__ = "index_generations"
    __table_args__ = (UniqueConstraint("id", "version_id", name="uq_restart_generation_version"),)
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("document_versions.id"))
    profile_ref: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(20))
    manifest_ref: Mapped[str | None] = mapped_column(String(512))


class ParsedChunk(Base):
    __tablename__ = "parsed_chunks"
    __table_args__ = (
        UniqueConstraint("generation_id", "ordinal", name="uq_restart_chunk_ordinal"),
        CheckConstraint("quality IN ('reliable','uncertain')", name="ck_restart_chunk_quality"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    generation_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("index_generations.id"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)
    anchor: Mapped[dict] = mapped_column(JSON)
    quality: Mapped[str] = mapped_column(String(20))
    confidence: Mapped[float | None] = mapped_column()
    table_data: Mapped[dict | None] = mapped_column(JSON)
    provenance: Mapped[dict] = mapped_column(JSON)


class ChunkEmbedding(Base):
    __tablename__ = "chunk_embeddings"
    chunk_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("parsed_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    profile: Mapped[str] = mapped_column(String(100))
    source_sha256: Mapped[str] = mapped_column(String(64))
    vector_b64: Mapped[str] = mapped_column(Text)
    signature: Mapped[str] = mapped_column(String(64))


class Conversation(Base):
    __tablename__ = "knowledge_conversations"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    actor_key: Mapped[str] = mapped_column(String(100), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ChatRun(Base):
    __tablename__ = "knowledge_chat_runs"
    __table_args__ = (
        CheckConstraint(
            "state IN ('queued','running','completed','evidence_insufficient',"
            "'unsupported_calculation','context_changed','failed')",
            name="ck_restart_chat_state",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("knowledge_conversations.id"), index=True
    )
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    question: Mapped[str | None] = mapped_column(Text)
    selection: Mapped[dict] = mapped_column(JSON)
    query_scope: Mapped[str] = mapped_column(String(20))
    source_choice: Mapped[str | None] = mapped_column(String(20))
    web_choice: Mapped[dict] = mapped_column(JSON, default=lambda: {"enabled": False})
    state: Mapped[str] = mapped_column(String(30), default="queued")
    safe_error: Mapped[str | None] = mapped_column(String(80))
    plan: Mapped[list] = mapped_column(JSON, default=list)
    token: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Citation(Base):
    __tablename__ = "knowledge_citations"
    __table_args__ = (
        CheckConstraint(
            "(web_result_id IS NOT NULL AND record_snapshot_id IS NULL "
            "AND document_id IS NULL AND version_id IS NULL AND chunk_id IS NULL) OR "
            "(web_result_id IS NULL AND record_snapshot_id IS NOT NULL AND document_id IS NULL "
            "AND version_id IS NULL AND chunk_id IS NULL) OR "
            "(web_result_id IS NULL AND record_snapshot_id IS NULL "
            "AND document_id IS NOT NULL AND version_id IS NOT NULL)",
            name="ck_restart_citation_kind",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("knowledge_chat_runs.id"), index=True
    )
    document_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("document_versions.id")
    )
    chunk_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("parsed_chunks.id")
    )
    cleared: Mapped[bool] = mapped_column(default=False)
    record_snapshot_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("business.record_snapshots.id")
    )
    field_codes: Mapped[list | None] = mapped_column(JSON)
    web_result_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("web_results.id", use_alter=True)
    )


class AnswerSegment(Base):
    __tablename__ = "knowledge_answer_segments"
    __table_args__ = (
        UniqueConstraint("run_id", "ordinal", name="uq_restart_answer_ordinal"),
        CheckConstraint("kind IN ('summary','excerpt')", name="ck_restart_answer_kind"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("knowledge_chat_runs.id"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    body: Mapped[str | None] = mapped_column(Text)
    source_ids: Mapped[list] = mapped_column(JSON)
    cleared: Mapped[bool] = mapped_column(default=False)


class VersionSafetyState(Base):
    __tablename__ = "version_safety_states"
    __table_args__ = (
        CheckConstraint(
            "state IN ('unknown','passed','isolated','infected','purged')",
            name="ck_restart_version_safety",
        ),
    )
    version_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("document_versions.id"), primary_key=True
    )
    state: Mapped[str] = mapped_column(String(20), default="unknown")
    effective_receipt_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    latest_receipt_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("scan_receipts.id")
    )
    revision: Mapped[int] = mapped_column(default=1)
    isolation_event_ref: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))


class ScanReceipt(Base):
    __tablename__ = "scan_receipts"
    __table_args__ = (
        CheckConstraint(
            "result IN ('passed','infected','unknown','failed')", name="ck_restart_scan_result"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    object_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("file_objects.id"))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    engine_ref: Mapped[str] = mapped_column(String(128))
    evidence_kind: Mapped[str] = mapped_column(String(30))
    policy_revision: Mapped[int] = mapped_column(Integer)
    result: Mapped[str] = mapped_column(String(20))
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VersionCandidate(Base):
    __tablename__ = "version_candidates"
    __table_args__ = (
        UniqueConstraint("id", "document_id", name="uq_restart_candidate_document"),
        ForeignKeyConstraint(
            ["version_id", "document_id"], ["document_versions.id", "document_versions.document_id"]
        ),
        ForeignKeyConstraint(
            ["generation_id", "version_id"],
            ["index_generations.id", "index_generations.version_id"],
            name="fk_restart_candidate_generation",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    generation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    intake_attempt_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    origin: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(30))
    submitted_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    revision: Mapped[int] = mapped_column(default=1)


Index(
    "uq_restart_manual_candidate",
    VersionCandidate.document_id,
    unique=True,
    postgresql_where=text(
        "origin = 'manual' AND state IN "
        "('uploading','scanning','processing','ready','pending_review','failed','blocked')"
    ),
    sqlite_where=text(
        "origin = 'manual' AND state IN "
        "('uploading','scanning','processing','ready','pending_review','failed','blocked')"
    ),
)


class DocumentGrant(Base):
    __tablename__ = "document_grants"
    __table_args__ = (
        CheckConstraint(
            "state IN ('active','revoked','suspended_unlisted')", name="ck_restart_grant_state"
        ),
        CheckConstraint(
            "(target_kind = 'department' AND department_id IS NOT NULL "
            "AND customer_unit_id IS NULL AND customer_user_id IS NULL) OR "
            "(target_kind = 'customer_unit' AND department_id IS NULL "
            "AND customer_unit_id IS NOT NULL AND customer_user_id IS NULL) OR "
            "(target_kind = 'customer_account' AND department_id IS NULL "
            "AND customer_unit_id IS NULL AND customer_user_id IS NOT NULL) OR "
            "(target_kind IN ('company','public') AND department_id IS NULL "
            "AND customer_unit_id IS NULL AND customer_user_id IS NULL)",
            name="ck_restart_grant_target",
        ),
        ForeignKeyConstraint(
            ["customer_user_id", "customer_kind"], ["users.id", "users.account_kind"]
        ),
        CheckConstraint("customer_kind = 'customer'", name="ck_restart_grant_customer"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    target_kind: Mapped[str] = mapped_column(String(30))
    department_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("departments.id")
    )
    customer_unit_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("customer_units.id")
    )
    customer_user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    customer_kind: Mapped[str] = mapped_column(String(20), default="customer")
    state: Mapped[str] = mapped_column(String(30))
    activation_request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    revision: Mapped[int] = mapped_column(default=1)


Index(
    "uq_restart_document_target",
    DocumentGrant.document_id,
    DocumentGrant.target_kind,
    func.coalesce(
        UUIDAsText(DocumentGrant.department_id),
        UUIDAsText(DocumentGrant.customer_unit_id),
        UUIDAsText(DocumentGrant.customer_user_id),
        "",
    ),
    unique=True,
)


class ProcessingPolicy(Base):
    __tablename__ = "processing_policies"
    document_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("documents.id"), primary_key=True
    )
    external_processing_forbidden: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=1)
    changed_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RedactedDocumentLink(Base):
    __tablename__ = "redacted_document_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["basis_version_id", "source_document_id"],
            ["document_versions.id", "document_versions.document_id"],
        ),
        CheckConstraint(
            "source_document_id != redacted_document_id", name="ck_restart_redacted_independent"
        ),
        UniqueConstraint(
            "source_document_id", "redacted_document_id", name="uq_restart_redacted_pair"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    source_document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    basis_version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    redacted_document_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("documents.id")
    )
    created_by: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    reviewed_event_ref: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))


class ReviewNotice(Base):
    __tablename__ = "document_review_notices"
    __table_args__ = (UniqueConstraint("link_id", "event_id", name="uq_restart_review_notice"),)
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    link_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("redacted_document_links.id")
    )
    event_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("outbox_events.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class IntakeAttempt(Base):
    __tablename__ = "intake_attempts"
    __table_args__ = (
        CheckConstraint("size > 0 AND part_bytes > 0", name="ck_restart_intake_size"),
        CheckConstraint(
            "state IN ('uploading','scanning','accepted','rejected','withdrawn')",
            name="ck_restart_intake_state",
        ),
        CheckConstraint(
            "cleanup_state IN ('not_needed','pending','retry_wait','complete')",
            name="ck_restart_intake_cleanup",
        ),
        UniqueConstraint("object_id", name="uq_restart_intake_object"),
        ForeignKeyConstraint(
            ["candidate_id", "document_id"],
            ["version_candidates.id", "version_candidates.document_id"],
            name="fk_restart_intake_candidate",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    candidate_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("version_candidates.id"), unique=True
    )
    object_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("file_objects.id"))
    uploaded_by: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    title: Mapped[str | None] = mapped_column(String(512))
    filename: Mapped[str | None] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(128))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    part_bytes: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(30), default="uploading")
    cleanup_state: Mapped[str] = mapped_column(String(30), default="not_needed")
    safe_error: Mapped[str | None] = mapped_column(String(80))


class UploadPart(Base):
    __tablename__ = "upload_parts"
    __table_args__ = (CheckConstraint("number > 0 AND size > 0", name="ck_restart_upload_part"),)
    intake_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("intake_attempts.id"), primary_key=True
    )
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)


class FileTask(Base):
    __tablename__ = "file_tasks"
    __table_args__ = (
        CheckConstraint(
            "phase IN ('scan','processing','cleanup')", name="ck_restart_file_task_phase"
        ),
        CheckConstraint(
            "state IN ('queued','running','complete','cancelled')",
            name="ck_restart_file_task_state",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    candidate_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("version_candidates.id")
    )
    version_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("document_versions.id")
    )
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    phase: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(30), default="queued")
    token: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    safety_revision: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ProcessingRun(Base):
    __tablename__ = "processing_runs"
    __table_args__ = (
        UniqueConstraint("task_id", "attempt", name="uq_restart_processing_attempt"),
        CheckConstraint(
            "state IN ('queued','running','ready','limited','failed','cancelled')",
            name="ck_restart_processing_state",
        ),
        CheckConstraint(
            "evidence_kind IN ('test','real','unavailable')", name="ck_restart_processing_evidence"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("document_versions.id"))
    task_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("file_tasks.id"))
    parser_profile: Mapped[str] = mapped_column(String(128))
    evidence_kind: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(30))
    error_code: Mapped[str | None] = mapped_column(String(80))
    attempt: Mapped[int] = mapped_column(Integer)
    policy_revision: Mapped[int] = mapped_column(Integer)


class ContentGrant(Base):
    __tablename__ = "content_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_content_version",
        ),
        CheckConstraint(
            "(actor_user_id IS NULL) != (visitor_session_id IS NULL)",
            name="ck_restart_content_actor",
        ),
        CheckConstraint(
            "purpose IN ('preview','download','trace')", name="ck_restart_content_purpose"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("document_versions.id"))
    actor_user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    visitor_session_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    purpose: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_approval_version",
        ),
        CheckConstraint(
            "action IN ('open_scope','activate_version','restore_version_safety',"
            "'revoke_scope','unlist','restore')",
            name="ck_restart_approval_action",
        ),
        ForeignKeyConstraint(
            ["candidate_id", "document_id"],
            ["version_candidates.id", "version_candidates.document_id"],
            name="fk_restart_approval_candidate",
        ),
        ForeignKeyConstraint(
            ["generation_id", "version_id"],
            ["index_generations.id", "index_generations.version_id"],
            name="fk_restart_approval_generation",
        ),
        CheckConstraint(
            "state IN ('waiting_ready','pending','applied','partial','rejected',"
            "'withdrawn','stale','cancelled')",
            name="ck_restart_approval_state",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    action: Mapped[str] = mapped_column(String(30), default="open_scope")
    candidate_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    generation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    scan_receipt_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("scan_receipts.id")
    )
    submitted_by: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    state: Mapped[str] = mapped_column(String(30))
    revision: Mapped[int] = mapped_column(default=1)
    basis_revision: Mapped[int] = mapped_column(Integer)
    basis: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ApprovalTarget(Base):
    __tablename__ = "approval_targets"
    __table_args__ = (
        CheckConstraint(
            "(target_kind IN ('department','customer_unit','customer_account','document') "
            "AND target_id IS NOT NULL) OR "
            "(target_kind IN ('company','public') AND target_id IS NULL)",
            name="ck_restart_approval_target",
        ),
        CheckConstraint(
            "state IN ('waiting_ready','pending','applied','rejected','withdrawn','stale',"
            "'cancelled_target_invalid','cancelled_owner_inactive')",
            name="ck_restart_approval_target_state",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("approval_requests.id"))
    target_kind: Mapped[str] = mapped_column(String(30))
    target_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    review_route: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column(default=1)
    basis: Mapped[dict] = mapped_column(JSON)


Index(
    "uq_restart_approval_target",
    ApprovalTarget.request_id,
    ApprovalTarget.target_kind,
    func.coalesce(UUIDAsText(ApprovalTarget.target_id), ""),
    unique=True,
)


class ApprovalDecision(Base):
    __tablename__ = "approval_decisions"
    __table_args__ = (
        CheckConstraint("decision IN ('approve','reject')", name="ck_restart_approval_decision"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("approval_requests.id"))
    target_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("approval_targets.id"), unique=True
    )
    decision: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    reason: Mapped[str | None] = mapped_column(String(2000))
    public_content_checked: Mapped[bool] = mapped_column(default=False)
    basis_revision: Mapped[int] = mapped_column(Integer)
    before_scopes: Mapped[list] = mapped_column(JSON)
    after_scopes: Mapped[list] = mapped_column(JSON)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ScopeChangeBatch(Base):
    __tablename__ = "batch_operations"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("operations.id"), unique=True
    )
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ScopeChangeItem(Base):
    __tablename__ = "batch_items"
    __table_args__ = (
        UniqueConstraint("batch_id", "position", name="uq_restart_batch_position"),
        CheckConstraint(
            "state IN ('queued','pending','applied','rejected','failed','cancelled','conflict')",
            name="ck_restart_batch_item_state",
        ),
        CheckConstraint(
            "action IN ('open_scope','revoke_scope','restore')", name="ck_restart_batch_item_action"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    batch_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("batch_operations.id"))
    position: Mapped[int] = mapped_column(Integer)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    action: Mapped[str] = mapped_column(String(30), default="open_scope")
    target_kind: Mapped[str] = mapped_column(String(30))
    target_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    expected_revision: Mapped[int] = mapped_column(Integer)
    approval_request_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("approval_requests.id")
    )
    approval_target_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("approval_targets.id")
    )
    state: Mapped[str] = mapped_column(String(30), default="queued")
    safe_error: Mapped[str | None] = mapped_column(String(80))


class DocumentLifecycleEvent(Base):
    __tablename__ = "document_lifecycle_events"
    __table_args__ = (
        UniqueConstraint("document_id", "document_revision", name="uq_restart_lifecycle_revision"),
        CheckConstraint("action IN ('unlist','restore')", name="ck_restart_lifecycle_action"),
        CheckConstraint(
            "(review_route = 'department' AND department_id IS NOT NULL) OR "
            "(review_route = 'company' AND department_id IS NULL)",
            name="ck_restart_lifecycle_route",
        ),
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            name="fk_restart_lifecycle_version",
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    document_revision: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(30))
    before_scopes: Mapped[list] = mapped_column(JSON)
    after_scopes: Mapped[list] = mapped_column(JSON)
    review_route: Mapped[str] = mapped_column(String(30))
    department_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("departments.id")
    )
    unlist_event_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("document_lifecycle_events.id")
    )
    approval_request_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("approval_requests.id")
    )
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    actor_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class IsolationPlan(Base):
    __tablename__ = "personal_isolation_plans"
    __table_args__ = (
        CheckConstraint(
            "state IN ('isolated','cancelled','superseded','purge_committed','ineligible')",
            name="ck_restart_isolation_state",
        ),
        CheckConstraint("due_at > effective_at", name="ck_restart_isolation_due"),
        UniqueConstraint("document_id", "status_event_id", name="uq_restart_isolation_event"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    status_event_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("account_status_events.id")
    )
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    prior_lifecycle: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(30), default="isolated")
    cancelled_by_event_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))


class MaintenanceHandover(Base):
    __tablename__ = "maintenance_handovers"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending','superseded','cancelled','assigned')",
            name="ck_restart_handover_state",
        ),
        UniqueConstraint("document_id", "status_event_id", name="uq_restart_handover_event"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    former_maintainer_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    status_event_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    state: Mapped[str] = mapped_column(String(30), default="pending")
    assigned_to: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class PersonalPurge(Base):
    __tablename__ = "personal_purge_operations"
    __table_args__ = (
        UniqueConstraint("document_id", name="uq_restart_personal_purge_document"),
        CheckConstraint(
            "runtime_state IN ('pending','purging','retry_wait','complete',"
            "'intervention_required')",
            name="ck_restart_purge_runtime",
        ),
        CheckConstraint(
            "backup_state IN ('unassessed','isolated_dirty','complete','overdue')",
            name="ck_restart_purge_backup",
        ),
        CheckConstraint(
            "trigger_kind IN ('owner_request','isolation_expired')", name="ck_restart_purge_trigger"
        ),
        CheckConstraint("backup_deadline_at > effective_at", name="ck_restart_purge_deadline"),
        CheckConstraint(
            "fact_sequence > 0 AND attempt >= 0 AND revision >= 1", name="ck_restart_purge_sequence"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    trigger_kind: Mapped[str] = mapped_column(String(30))
    trigger_event_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    backup_deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fact_sequence: Mapped[int] = mapped_column(Integer)
    runtime_state: Mapped[str] = mapped_column(String(30), default="pending")
    backup_state: Mapped[str] = mapped_column(String(30), default="unassessed")
    attempt: Mapped[int] = mapped_column(default=0)
    safe_error: Mapped[str | None] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(default=1)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PurgeStep(Base):
    __tablename__ = "personal_purge_steps"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending','complete','retry_wait')", name="ck_restart_purge_step_state"
        ),
        CheckConstraint(
            "layer IN ('originals','intake','metadata')", name="ck_restart_purge_layer"
        ),
        CheckConstraint("attempt >= 0", name="ck_restart_purge_step_attempt"),
        UniqueConstraint("purge_id", "layer", "resource_id", name="uq_restart_purge_step"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    purge_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("personal_purge_operations.id")
    )
    layer: Mapped[str] = mapped_column(String(30))
    resource_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    state: Mapped[str] = mapped_column(String(30), default="pending")
    attempt: Mapped[int] = mapped_column(default=0)
    safe_error: Mapped[str | None] = mapped_column(String(80))
    evidence_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ManagedBackup(Base):
    __tablename__ = "managed_backups"
    __table_args__ = (
        CheckConstraint(
            "state IN ('creating','available','isolated_dirty','retired')",
            name="ck_restart_backup_state",
        ),
        CheckConstraint("fact_sequence >= 0", name="ck_restart_backup_sequence"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    state: Mapped[str] = mapped_column(String(30), default="available")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fact_sequence: Mapped[int] = mapped_column(Integer)
    document_ids: Mapped[list] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PurgeBackup(Base):
    __tablename__ = "purge_backup_links"
    __table_args__ = (
        CheckConstraint(
            "state IN ('isolated_dirty','retired')", name="ck_restart_purge_link_state"
        ),
    )
    purge_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("personal_purge_operations.id"), primary_key=True
    )
    backup_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(30), default="isolated_dirty")
    evidence_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RecoveryRun(Base):
    __tablename__ = "recovery_runs"
    __table_args__ = (
        CheckConstraint(
            "state IN ('isolated_restore','facts_loaded','replaying','verifying',"
            "'ready_to_open','open','blocked')",
            name="ck_restart_recovery_run_state",
        ),
        CheckConstraint(
            "fact_sequence >= 0 AND verified_sequence >= 0", name="ck_restart_recovery_sequences"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    backup_id: Mapped[str] = mapped_column(Uuid(as_uuid=False))
    state: Mapped[str] = mapped_column(String(30), default="isolated_restore")
    fact_sequence: Mapped[int] = mapped_column(default=0)
    verified_sequence: Mapped[int] = mapped_column(default=0)
    safe_error: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
