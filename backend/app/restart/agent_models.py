"""Transient, account-bound agent tasks. Original histories remain in the document model."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.restart.models import Base, new_id, now


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"), index=True)
    caller_ref: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(30), default="active")
    web_enabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentCache(Base):
    __tablename__ = "agent_file_caches"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("agent_tasks.id"))
    document_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("document_versions.id"))
    state: Mapped[str] = mapped_column(String(30), default="writing")
    storage_ref: Mapped[str | None] = mapped_column(String(200))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer, default=0)
    safe_error: Mapped[str | None] = mapped_column(String(80))
    cleanup_reason: Mapped[str | None] = mapped_column(String(80))
    cleanup_attempts: Mapped[int] = mapped_column(Integer, default=0)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentDownload(Base):
    __tablename__ = "agent_download_grants"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    cache_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("agent_file_caches.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AgentUpload(Base):
    __tablename__ = "agent_upload_bindings"
    task_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("agent_tasks.id"), primary_key=True
    )
    upload_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("intake_attempts.id"), primary_key=True
    )


class AgentQuota(Base):
    __tablename__ = "agent_rate_windows"
    owner_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("users.id"), primary_key=True
    )
    bucket: Mapped[int] = mapped_column(Integer, primary_key=True)
    requests: Mapped[int] = mapped_column(Integer, default=0)
