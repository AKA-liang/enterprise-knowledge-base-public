from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.restart.schemas import OperationView, StrictModel, WorkScopeQuery


class ScopeTarget(StrictModel):
    kind: Literal["department", "company", "customer_unit", "customer_account", "public"]
    id: UUID | None = None

    @model_validator(mode="after")
    def target_id(self):
        if (self.kind in {"company", "public"}) != (self.id is None):
            raise ValueError("The target kind and ID must agree.")
        return self


ApprovalAction = Literal[
    "open_scope", "activate_version", "restore_version_safety", "revoke_scope", "unlist", "restore"
]


class ApprovalCreate(StrictModel):
    action: ApprovalAction
    version_id: UUID
    targets: list[ScopeTarget] = Field(default_factory=list, max_length=100)
    candidate_id: UUID | None = None
    scan_receipt_id: UUID | None = None

    @model_validator(mode="after")
    def unique_targets(self):
        if self.action in {"open_scope", "revoke_scope"}:
            if not self.targets or self.candidate_id or self.scan_receipt_id:
                raise ValueError("Scope changes require targets only.")
        elif self.action == "restore":
            if self.candidate_id or self.scan_receipt_id:
                raise ValueError("Recovery binds a source version and retained targets only.")
        elif self.targets:
            raise ValueError("Whole-version actions cannot select publication targets.")
        elif self.action == "activate_version" and (not self.candidate_id or self.scan_receipt_id):
            raise ValueError("Activation requires an exact candidate.")
        elif self.action == "restore_version_safety" and (
            not self.scan_receipt_id or self.candidate_id
        ):
            raise ValueError("Safety restoration requires an exact scan receipt.")
        elif self.action == "unlist" and (self.candidate_id or self.scan_receipt_id):
            raise ValueError("Unlisting requires the current version only.")
        if len({(t.kind, t.id) for t in self.targets}) != len(self.targets):
            raise ValueError("Targets must be distinct.")
        return self


class ApprovalDecisionCreate(StrictModel):
    target_item_ids: list[UUID] = Field(min_length=1, max_length=100)
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=2000)
    public_content_checked: bool = False

    @model_validator(mode="after")
    def reason_and_items(self):
        if self.reason is not None:
            self.reason = self.reason.strip() or None
        if self.decision == "reject" and not self.reason:
            raise ValueError("A rejection reason is required.")
        if len(set(self.target_item_ids)) != len(self.target_item_ids):
            raise ValueError("Items must be distinct.")
        return self


class ApprovalQuery(WorkScopeQuery):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    state: (
        Literal[
            "waiting_ready",
            "pending",
            "applied",
            "partial",
            "rejected",
            "withdrawn",
            "stale",
            "cancelled",
        ]
        | None
    ) = None
    mode: Literal["actionable", "submitted"] = "actionable"


class DecisionView(StrictModel):
    decision: str
    actor_id: UUID
    reason: str | None
    public_content_checked: bool
    decided_at: datetime


class ReviewTarget(StrictModel):
    kind: Literal[
        "department", "company", "customer_unit", "customer_account", "public", "document"
    ]
    id: UUID | None = None


class ApprovalTargetView(StrictModel):
    id: UUID
    target: ReviewTarget
    review_route: str
    state: str
    revision: int
    allowed_actions: list[str]
    decision: DecisionView | None


class ApprovalView(StrictModel):
    id: UUID
    document_id: UUID
    version_id: UUID
    title: str | None
    action: ApprovalAction
    candidate_id: UUID | None = None
    generation_id: UUID | None = None
    scan_receipt_id: UUID | None = None
    submitted_by: UUID
    state: str
    revision: int
    basis_revision: int
    ready: bool
    content_available: bool = False
    allowed_actions: list[str]
    targets: list[ApprovalTargetView]
    created_at: datetime


class ApprovalCommandResult(OperationView):
    resource: ApprovalView | None = None


class ScopeBatchEntry(StrictModel):
    document_id: UUID
    action: Literal["open_scope", "revoke_scope", "restore"]
    target: ScopeTarget
    version_id: UUID
    expected_revision: int = Field(ge=1)


class ScopeBatchCreate(StrictModel):
    items: list[ScopeBatchEntry] = Field(min_length=1, max_length=100)


class ScopeBatchDecisionEntry(StrictModel):
    item_id: UUID
    expected_revision: int = Field(ge=1)


class ScopeBatchDecision(StrictModel):
    items: list[ScopeBatchDecisionEntry] = Field(min_length=1, max_length=100)
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=2000)
    public_content_checked: bool = False

    @model_validator(mode="after")
    def validate_decision(self):
        ApprovalDecisionCreate(
            target_item_ids=[i.item_id for i in self.items],
            decision=self.decision,
            reason=self.reason,
            public_content_checked=self.public_content_checked,
        )
        return self


class ScopeBatchItemView(StrictModel):
    id: UUID
    document_id: UUID
    version_id: UUID
    action: Literal["open_scope", "revoke_scope", "restore"] = "open_scope"
    target: ScopeTarget
    state: str
    safe_error: str | None
    approval_request_id: UUID | None
    approval_target_id: UUID | None
    expected_revision: int | None
    allowed_actions: list[str]


class ScopeBatchView(StrictModel):
    id: UUID
    state: str
    revision: int
    counts: dict[str, int]
    items: list[ScopeBatchItemView]
    item_results: dict[UUID, str] = Field(default_factory=dict)


class ScopeBatchCommandResult(OperationView):
    resource: ScopeBatchView | None = None
