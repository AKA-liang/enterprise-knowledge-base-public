import math
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.restart.schemas import OperationView, StrictModel


class BusinessTarget(StrictModel):
    kind: Literal["company", "department", "employee", "customer_unit", "customer_account"]
    id: UUID | None = None

    @model_validator(mode="after")
    def identity(self):
        if (self.kind == "company") != (self.id is None):
            raise ValueError("The target requires an appropriate ID.")
        return self


class BusinessGrants(StrictModel):
    targets: list[BusinessTarget] = Field(max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len({(t.kind, t.id) for t in self.targets}) != len(self.targets):
            raise ValueError("Duplicate target.")
        return self


class CustomerFields(StrictModel):
    allowed_field_codes: list[str] = Field(max_length=100)


class BusinessPolicy(StrictModel):
    external_processing_forbidden: bool


class BusinessFilter(StrictModel):
    field: str = Field(min_length=1, max_length=80)
    op: Literal["eq", "in", "range", "contains"]
    value: str | int | float | bool | None | list[str | int | float | bool | None]


class BusinessSort(StrictModel):
    field: str
    descending: bool = False


class RecordQuery(StrictModel):
    object_ids: list[UUID] = Field(default_factory=list, max_length=100)
    type_code: str | None = None
    filters: list[BusinessFilter] = Field(default_factory=list, max_length=20)
    field_codes: list[str] | None = Field(default=None, max_length=100)
    sort: BusinessSort | None = None
    cursor: str | None = None
    limit: int = Field(default=20, ge=1, le=50)


class BusinessDocument(StrictModel):
    field_code: str
    document_id: UUID
    version_id: UUID
    title: str


class RecordView(StrictModel):
    object_ref: UUID
    record_ref: UUID
    allowed_fields: dict
    allowed_provenance: dict
    document_links: list[BusinessDocument] = Field(default_factory=list)
    newer_version_available: bool = False
    sync_error: str | None = None


class RecordPage(StrictModel):
    items: list[RecordView]
    next_cursor: str | None = None
    has_more: bool = False


class BusinessTypeView(StrictModel):
    id: UUID
    code: str
    field_registry: dict
    revision: int


class CustomerFieldsView(CustomerFields):
    type_id: UUID
    revision: int


class BusinessObjectView(StrictModel):
    id: UUID
    type_id: UUID
    source_identity_ref: UUID
    query_state: str
    revision: int
    grants: list[BusinessTarget]
    external_processing_forbidden: bool
    sync_error: str | None


class BusinessCommandResult(StrictModel):
    operation: OperationView
    resource: BusinessObjectView | CustomerFieldsView


class OrderingEvidence(StrictModel):
    contract: str = Field(max_length=100)
    sequence: int = Field(ge=0)


class SourceEvent(StrictModel):
    connection_ref: UUID
    object_kind: Literal["document", "record"]
    external_key: str = Field(min_length=1, max_length=200)
    source_version_key: str = Field(min_length=1, max_length=200)
    ordering_evidence: OrderingEvidence | None = None
    state: Literal["active", "deleted", "invalid"]
    source_updated_at: AwareDatetime
    type_code: str | None = None
    raw_fields: dict | None = Field(default=None, max_length=100)
    document_links: dict[str, list[UUID]] = Field(default_factory=dict, max_length=20)
    title: str | None = Field(default=None, max_length=512)
    filename: str | None = Field(default=None, max_length=255)
    declared_format: str | None = None
    content_base64: str | None = Field(default=None, max_length=90000000)

    @model_validator(mode="after")
    def source_shape(self):
        if self.raw_fields and any(
            type(v) not in {str, int, float, bool, type(None)}
            or isinstance(v, float)
            and not math.isfinite(v)
            for v in self.raw_fields.values()
        ):
            raise ValueError("Original record fields must contain finite registered scalar values.")
        if self.state == "active":
            if self.object_kind == "record" and (
                not self.type_code or self.raw_fields is None or self.content_base64 is not None
            ):
                raise ValueError(
                    "An active business record requires its registered type and original fields."
                )
            if self.object_kind == "document" and (
                self.raw_fields is not None or self.document_links
            ):
                raise ValueError("Documents use their original-file intake.")
        return self


class SourceConnectionView(StrictModel):
    id: UUID
    name: str
    source_kind: str
    configuration_ref: str
    ordering_contract: str | None
    enabled: bool
    last_poll_success_at: datetime | None
    safe_error: str | None
    revision: int


class SyncRunView(StrictModel):
    id: UUID
    identity_ref: UUID
    connection_ref: UUID
    operation_id: UUID
    object_kind: str
    document_id: UUID | None = None
    object_ref: UUID | None = None
    candidate_id: UUID | None
    version_id: UUID | None
    source_version_key: str
    state: str
    safe_error: str | None
    source_updated_at: datetime
    received_at: datetime
    ready_at: datetime | None
    effective_at: datetime | None
    last_success_at: datetime | None
    last_effective_at: datetime | None
    revision: int


class SourceAccepted(StrictModel):
    operation_id: UUID
    sync_run_id: UUID
    state: str
