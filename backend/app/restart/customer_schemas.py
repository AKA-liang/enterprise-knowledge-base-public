from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import EmailStr, Field, SecretStr, field_validator, model_validator

from app.restart.schemas import (
    AccountCreate,
    DepartmentQuery,
    OperationView,
    PatchModel,
    StrictModel,
)


class CustomerRegistration(StrictModel):
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=1024)
    display_name: str | None = Field(default=None, max_length=128)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=64)

    @field_validator("username")
    @classmethod
    def normalize(cls, value):
        return AccountCreate.valid_username(value)


class CustomerUnitCreate(StrictModel):
    name: str = Field(min_length=1, max_length=128)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Unit name cannot be blank.")
        return value.strip()


class CustomerUnitPatch(PatchModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    status: Literal["active", "inactive", "archived"] | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set or any(
            getattr(self, f) is None for f in self.model_fields_set
        ):
            raise ValueError("Provide non-null unit fields.")
        if "name" in self.model_fields_set:
            self.name = CustomerUnitCreate.nonblank(self.name)
        return self


class CustomerUnitView(StrictModel):
    id: UUID
    name: str
    status: str
    revision: int


class MembershipRequestCreate(StrictModel):
    unit_id: UUID | None = None
    proposed_unit_name: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def exactly_one(self):
        if (self.unit_id is None) == (self.proposed_unit_name is None):
            raise ValueError("Choose a unit or propose a name.")
        if self.proposed_unit_name is not None:
            self.proposed_unit_name = CustomerUnitCreate.nonblank(self.proposed_unit_name)
        return self


class MembershipDecision(StrictModel):
    decision: Literal["approve", "reject"]
    matched_unit_id: UUID | None = None

    @model_validator(mode="after")
    def reject_without_target(self):
        if self.decision == "reject" and self.matched_unit_id:
            raise ValueError("A rejected request cannot assign a unit.")
        return self


class MembershipRequestView(StrictModel):
    id: UUID
    customer_user_id: UUID
    requested_unit_id: UUID | None
    requested_unit_name: str | None
    state: str
    safe_reason: str | None
    decision_actor: UUID | None
    revision: int
    approved_unit_id: UUID | None = None


class MembershipRequestQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    state: Literal["pending", "approved", "rejected", "withdrawn", "invalidated"] | None = None


class EmptyCommand(StrictModel):
    pass


class CustomerCommandResult(OperationView):
    resource: CustomerUnitView | MembershipRequestView | None = None


class VisitorSessionView(StrictModel):
    session_id: UUID
    request_id: UUID
    expires_at: datetime
    capabilities: list[str]


CustomerUnitQuery = DepartmentQuery
