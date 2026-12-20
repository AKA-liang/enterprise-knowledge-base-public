"""Account-owned web evidence and saved-page provenance; bodies use the file pipeline."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.restart.models import Base, new_id, now


class WebSearch(Base):
    __tablename__ = "web_searches"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"), index=True)
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    run_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("knowledge_chat_runs.id"), unique=True
    )
    query: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(30), default="running")
    safe_error: Mapped[str | None] = mapped_column(String(80))
    provider_ref: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WebResult(Base):
    __tablename__ = "web_results"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    search_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("web_searches.id"))
    title: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(8192))
    snippet: Mapped[str] = mapped_column(Text)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WebCapture(Base):
    __tablename__ = "web_captures"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), ForeignKey("operations.id"))
    result_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("web_results.id"))
    document_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("documents.id"))
    candidate_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("version_candidates.id")
    )
    source_url: Mapped[str | None] = mapped_column(String(8192))
    state: Mapped[str] = mapped_column(String(30), default="fetching")
    safe_error: Mapped[str | None] = mapped_column(String(80))
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
