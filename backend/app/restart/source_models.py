"""Independent business schema and durable, versioned source inbox."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.restart.models import Base, new_id, now


class SourceConnection(Base):
    __tablename__ = "source_connections"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    source_kind: Mapped[str] = mapped_column(String(20))
    configuration_ref: Mapped[str] = mapped_column(String(100), unique=True)
    credential_digest: Mapped[str] = mapped_column(String(64))
    ordering_contract: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(default=True)
    cursor: Mapped[str | None] = mapped_column(String(1000))
    last_poll_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    safe_error: Mapped[str | None] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(default=1)


class SourceIdentity(Base):
    __tablename__ = "source_identities"
    __table_args__ = (
        UniqueConstraint(
            "connection_id", "object_kind", "external_key", name="uq_restart_source_identity"
        ),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    connection_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("source_connections.id")
    )
    object_kind: Mapped[str] = mapped_column(String(20))
    external_key: Mapped[str] = mapped_column(String(200))
    document_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    latest_order: Mapped[int | None]
    source_state: Mapped[str] = mapped_column(String(20), default="active")
    latest_ready_run_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    safe_error: Mapped[str | None] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(default=1)


class SourceSyncRun(Base):
    __tablename__ = "source_sync_runs"
    __table_args__ = (
        UniqueConstraint("identity_id", "source_version_key", name="uq_restart_source_version"),
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    identity_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("source_identities.id")
    )
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    source_version_key: Mapped[str] = mapped_column(String(200))
    fingerprint: Mapped[str] = mapped_column(String(64))
    source_order: Mapped[int | None]
    source_state: Mapped[str] = mapped_column(String(20))
    source_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(30), default="accepted")
    safe_error: Mapped[str | None] = mapped_column(String(80))
    payload: Mapped[dict] = mapped_column(JSON)
    candidate_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("version_candidates.id")
    )
    version_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("document_versions.id")
    )
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    revision: Mapped[int] = mapped_column(default=1)


class BusinessType(Base):
    __tablename__ = "object_types"
    __table_args__ = {"schema": "business"}
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(80), unique=True)
    field_registry: Mapped[dict] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(default=1)


class BusinessObject(Base):
    __tablename__ = "objects"
    __table_args__ = (
        UniqueConstraint("identity_id", name="uq_restart_business_identity"),
        ForeignKeyConstraint(
            ["current_snapshot_id", "id"],
            ["business.record_snapshots.id", "business.record_snapshots.object_id"],
            use_alter=True,
            name="fk_restart_business_current",
        ),
        CheckConstraint(
            "query_state IN ('available','unavailable','pending_restore')",
            name="ck_restart_business_state",
        ),
        {"schema": "business"},
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    type_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("business.object_types.id")
    )
    identity_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("source_identities.id")
    )
    query_state: Mapped[str] = mapped_column(String(30), default="available")
    current_snapshot_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    revision: Mapped[int] = mapped_column(default=1)
    authorization_revision: Mapped[int] = mapped_column(default=1)


class RecordSnapshot(Base):
    __tablename__ = "record_snapshots"
    __table_args__ = (
        UniqueConstraint("id", "object_id", name="uq_restart_record_object"),
        UniqueConstraint("run_id", name="uq_restart_record_run"),
        {"schema": "business"},
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    object_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("business.objects.id"))
    run_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("source_sync_runs.id"))
    raw_fields: Mapped[dict] = mapped_column(JSON)


class BusinessGrant(Base):
    __tablename__ = "object_grants"
    __table_args__ = (
        CheckConstraint(
            "target_kind IN ('company','department','employee','customer_unit','customer_account')",
            name="ck_restart_business_grant",
        ),
        {"schema": "business"},
    )
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    object_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("business.objects.id"))
    target_kind: Mapped[str] = mapped_column(String(30))
    target_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    state: Mapped[str] = mapped_column(String(20), default="active")
    changed_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    revision: Mapped[int] = mapped_column(default=1)


class CustomerFieldPolicy(Base):
    __tablename__ = "customer_field_policies"
    __table_args__ = {"schema": "business"}
    type_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("business.object_types.id"), primary_key=True
    )
    allowed_field_codes: Mapped[list] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(default=1)
    changed_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))


class BusinessProcessingPolicy(Base):
    __tablename__ = "business_processing_policies"
    __table_args__ = {"schema": "business"}
    object_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("business.objects.id"), primary_key=True
    )
    external_processing_forbidden: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=1)
    changed_by: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))


class BusinessDocumentLink(Base):
    __tablename__ = "business_document_links"
    __table_args__ = {"schema": "business"}
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    snapshot_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("business.record_snapshots.id")
    )
    field_code: Mapped[str] = mapped_column(String(80))
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
