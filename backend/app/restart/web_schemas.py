from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.restart.audit import aware
from app.restart.schemas import StrictModel


class WebSearchCreate(StrictModel):
    question: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    keywords: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def query_limit(self):
        # No truncation or model expansion: use exactly the user's chosen input.
        query = " ".join(self.keywords) if self.keywords else self.question
        if not query.strip() or len(query) > 128 or any(not k.strip() for k in self.keywords):
            raise ValueError("Provide a question or explicit keywords within 128 characters.")
        return self

    @property
    def outbound_query(self):
        return " ".join(self.keywords) if self.keywords else self.question


class WebResultView(StrictModel):
    id: UUID
    source_kind: Literal["web"] = "web"
    title: str
    url: str
    snippet: str
    retrieved_at: datetime

    @field_validator("retrieved_at")
    @classmethod
    def timestamp(cls, value):
        return aware(value).astimezone(UTC)


class WebSearchView(StrictModel):
    id: UUID
    operation_id: UUID
    status: str
    safe_error: str | None
    query: str
    results: list[WebResultView]


class WebSaveCreate(StrictModel):
    retention_confirmed: Literal[True]
    initial_processing_policy: bool


class WebCaptureView(StrictModel):
    id: UUID
    operation_id: UUID
    status: str
    safe_error: str | None
    document_id: UUID | None
    candidate_id: UUID | None
    source_url: str | None
    saved_at: datetime

    @field_validator("saved_at")
    @classmethod
    def timestamp(cls, value):
        return aware(value).astimezone(UTC)
