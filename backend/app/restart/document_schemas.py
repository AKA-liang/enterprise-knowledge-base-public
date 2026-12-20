from datetime import datetime
from uuid import UUID

from pydantic import Field

from app.restart.schemas import OperationView, StrictModel, WorkScopeQuery


class DocumentQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)


class DocumentWorklistQuery(DocumentQuery, WorkScopeQuery):
    pass


class VersionView(StrictModel):
    id: UUID
    version_number: int
    display_title: str | None
    original_filename: str | None
    media_type: str
    created_at: datetime
    safety_state: str
    effective: bool
    restoration_receipt_id: UUID | None = None
    allowed_actions: list[str] = Field(default_factory=list)


class PublicDocumentView(StrictModel):
    id: UUID
    title: str
    current_version_id: UUID
    media_type: str


class DocumentScopeView(StrictModel):
    kind: str
    id: UUID | None = None
    state: str
    target_active: bool


class DocumentView(StrictModel):
    id: UUID
    title: str | None
    current_version_id: UUID | None
    lifecycle: str
    revision: int
    authorization_revision: int
    origin_kind: str | None = None
    original_uploader_id: UUID | None = None
    maintainer_id: UUID | None = None
    first_shared_at: datetime | None = None
    external_processing_forbidden: bool | None = None
    policy_revision: int | None = None
    allowed_actions: list[str]
    scope_states: list[DocumentScopeView] = Field(default_factory=list)
    source_restoration_version_id: UUID | None = None
    source_governance_restore: bool = False


class MaintenanceAssignment(StrictModel):
    new_maintainer_user_id: UUID


class ProcessingPolicyPatch(StrictModel):
    external_processing_forbidden: bool


class RedactedLinkCreate(StrictModel):
    redacted_document_id: UUID
    basis_version_id: UUID


class ReviewNoticeView(StrictModel):
    id: UUID
    needs_review: bool = True
    source_document_id: UUID | None = None
    basis_version_id: UUID | None = None
    created_at: datetime


class DocumentCommandResult(OperationView):
    resource: DocumentView | None = None


class MaintainerOption(StrictModel):
    id: UUID
    username: str
    display_name: str
