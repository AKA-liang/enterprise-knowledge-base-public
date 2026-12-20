from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.restart.schemas import OperationView, StrictModel


class PrivatePurgeCreate(StrictModel):
    confirmed: Literal[True]


class PurgeQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)


class PurgeStepView(StrictModel):
    id: UUID
    layer: str
    resource_id: UUID
    state: str
    attempt: int
    safe_error: str | None
    evidence_id: UUID | None
    verified_at: datetime | None


class PurgeView(StrictModel):
    id: UUID
    document_id: UUID
    trigger_kind: str
    trigger_event_id: UUID | None
    effective_at: datetime
    backup_deadline_at: datetime
    runtime_state: str
    backup_state: str
    complete: bool
    overdue: bool
    retryable: bool
    revision: int
    attempt: int
    safe_error: str | None
    completed_at: datetime | None
    steps: list[PurgeStepView]


class PurgeCommandResult(OperationView):
    purge: PurgeView


class IsolationView(StrictModel):
    id: UUID
    document_id: UUID
    owner_id: UUID
    status_event_id: UUID
    effective_at: datetime
    due_at: datetime
    state: str


class HandoverView(StrictModel):
    id: UUID
    document_id: UUID
    title: str | None
    former_maintainer_id: UUID
    state: str
    assigned_to: UUID | None
    document_revision: int


class BackupView(StrictModel):
    id: UUID
    state: str
    captured_at: datetime
    fact_sequence: int
    retired_at: datetime | None


class RecoveryView(StrictModel):
    id: UUID
    backup_id: UUID
    state: str
    fact_sequence: int
    verified_sequence: int
    safe_error: str | None
    created_at: datetime
    verified_at: datetime | None
