from datetime import datetime
from ipaddress import ip_address
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.restart.schemas import OperationView, StrictModel


class LogQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    start: datetime | None = None
    end: datetime | None = None
    action: str | None = Field(default=None, max_length=80, pattern=r"^[a-z0-9_.]+$")
    result: str | None = Field(default=None, max_length=30, pattern=r"^[a-z0-9_]+$")
    actor_id: UUID | None = None
    document_id: UUID | None = None
    department_id: UUID | None = None

    @field_validator("start", "end")
    @classmethod
    def zoned(cls, value):
        if value and value.tzinfo is None:
            raise ValueError("A timezone is required.")
        return value

    @model_validator(mode="after")
    def ordered(self):
        if self.start and self.end and self.start > self.end:
            raise ValueError("Invalid time window.")
        return self


class SecurityQuery(LogQuery):
    ip_address: str | None = Field(default=None, max_length=45)

    @field_validator("ip_address")
    @classmethod
    def normalized(cls, value):
        return str(ip_address(value)) if value else None


class LogScope(StrictModel):
    kind: Literal["company", "public", "department", "customer_unit", "customer_account"]
    id: UUID | None = None


class LogView(StrictModel):
    event_id: UUID
    occurred_at: datetime
    action: str
    result: str
    document_id: UUID | None = None
    version_id: UUID | None = None
    summary_only: bool = False
    actor_id: UUID | None = None
    caller_ref: str | None = None
    request_id: UUID | None = None
    operation_id: UUID | None = None
    resource_id: UUID | None = None
    safe_error: str | None = None
    scopes: list[LogScope] = []
    details: dict = {}


class LogPage(StrictModel):
    items: list[LogView]
    total: int
    has_more: bool
    next_cursor: str | None


class SecurityEventView(StrictModel):
    event_id: UUID
    occurred_at: datetime
    ip_address: str | None
    visitor_session_id: UUID | None
    request_id: UUID
    action: str
    resource_ref: str
    resource_id: UUID | None
    result: str
    http_status: int


class SecurityPage(StrictModel):
    items: list[SecurityEventView]
    total: int
    has_more: bool
    next_cursor: str | None
    retention_days: int
    policy_revision: int


class SecurityGrantSet(StrictModel):
    enabled: bool


class SecurityGrantView(StrictModel):
    user_id: UUID
    enabled: bool
    effective: bool
    granted_by: UUID | None = None
    valid_from: datetime | None = None
    revoked_at: datetime | None = None
    revision: int


class RetentionSet(StrictModel):
    # Storage uses SQL INTEGER; huge values are capped only by its representable range.
    days: int = Field(strict=True, ge=1, le=2147483647)


class CleanupView(StrictModel):
    id: UUID
    policy_revision: int
    cutoff: datetime
    state: Literal["queued", "complete", "retry"]
    deleted_count: int
    attempt: int
    safe_error: str | None
    created_at: datetime
    completed_at: datetime | None


class RetentionView(StrictModel):
    days: int
    revision: int
    updated_at: datetime
    last_cleanup: CleanupView | None


class AuditCommandResult(OperationView):
    grant: SecurityGrantView | None = None
    policy: RetentionView | None = None
    cleanup: CleanupView | None = None
