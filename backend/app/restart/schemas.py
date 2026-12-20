import unicodedata
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


def login_key(username: str) -> str:
    return unicodedata.normalize("NFKC", username.strip()).casefold()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class WorkScopeQuery(StrictModel):
    work_scope: Literal["all", "mine", "company", "department"] = "all"
    department_id: UUID | None = None

    @model_validator(mode="after")
    def department_scope(self):
        if (self.work_scope == "department") != (self.department_id is not None):
            raise ValueError("Only department work scopes require a department ID.")
        return self


class WorkScopeView(StrictModel):
    key: str
    kind: Literal["all", "mine", "company", "department"]
    department_id: UUID | None = None
    label: str


class PatchModel(StrictModel):
    # Omitted fields leave stored values intact; explicit null may clear them.
    pass


class AccountCreate(StrictModel):
    username: str = Field(min_length=1, max_length=128)
    account_kind: Literal["employee", "customer"]
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    temporary_password: SecretStr = Field(min_length=1, max_length=1024)
    force_password_reset: Literal[True] = True
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=64)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        key = login_key(value)
        if not key or len(key) > 128 or any(unicodedata.category(c).startswith("C") for c in key):
            raise ValueError("Invalid username.")
        return key


class AccountPatch(PatchModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set or (
            "display_name" in self.model_fields_set and self.display_name is None
        ):
            raise ValueError("At least one permitted contact/display field is required.")
        return self


class DepartmentCreate(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    parent_id: UUID | None = None

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A department name is required.")
        return value.strip()


class DepartmentPatch(PatchModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    parent_id: UUID | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set or (
            "name" in self.model_fields_set and not (self.name or "").strip()
        ):
            raise ValueError("At least one permitted field is required.")
        return self


class AccountStatus(StrictModel):
    action: Literal["disable", "enable", "offboard"]


class DepartmentStatus(StrictModel):
    action: Literal["deactivate", "reactivate", "archive"]


class MembershipSet(StrictModel):
    department_ids: list[UUID] = Field(max_length=1000)


class RoleInput(StrictModel):
    role: Literal["system_admin", "company_knowledge_admin", "department_knowledge_admin"]
    scope_kind: Literal["company", "department"]
    scope_id: UUID | None = None

    @model_validator(mode="after")
    def matching_scope(self):
        if self.role == "department_knowledge_admin":
            valid = self.scope_kind == "department" and self.scope_id is not None
        else:
            valid = self.scope_kind == "company" and self.scope_id is None
        if not valid:
            raise ValueError("The role and scope must match.")
        return self


class RoleSet(StrictModel):
    assignments: list[RoleInput] = Field(max_length=1000)


class RoleView(StrictModel):
    role: str
    scope_kind: str
    scope_id: UUID | None


class AccountView(StrictModel):
    id: UUID
    username: str
    account_kind: str
    display_name: str
    status: str
    email: str | None
    phone: str | None
    department_ids: list[UUID]
    role_assignments: list[RoleView]
    access_revision: int
    revision: int
    identity_operation_id: UUID | None
    customer_unit_id: UUID | None = None


class DepartmentView(StrictModel):
    id: UUID
    name: str
    parent_id: UUID | None
    status: str
    revision: int


class ResourceRef(StrictModel):
    kind: str
    id: UUID


class OperationView(StrictModel):
    operation_id: UUID
    state: Literal["pending", "applied", "pending_reconciliation", "failed"]
    phase: str
    result_ref: ResourceRef | None
    safe_error: str | None
    retryable: bool
    revision: int
    status_url: str


class CommandResult(OperationView):
    resource: AccountView | DepartmentView | None = None


class MeView(StrictModel):
    user_id: UUID
    username: str
    account_kind: str
    display_name: str
    status: str
    department_ids: list[UUID]
    role_assignments: list[RoleView]
    access_revision: int
    capabilities: list[str]
    customer_unit_id: UUID | None = None
    customer_unit_name: str | None = None
    actor: "ActorRefView | None" = None
    context_revision: int = 0
    work_scopes: list[WorkScopeView] = Field(default_factory=list)


class Page[T](StrictModel):
    items: list[T]
    next_cursor: str | None
    has_more: bool


class AccountQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    search: str | None = Field(default=None, max_length=128)
    status: Literal["pending_identity", "active", "disabled", "offboarded"] | None = None
    account_kind: Literal["employee", "customer"] | None = None


class DepartmentQuery(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    search: str | None = Field(default=None, max_length=128)
    status: Literal["active", "inactive", "archived"] | None = None


class CapabilitiesView(StrictModel):
    actions: list[str]
    implemented_stage: str
    supported_upload_formats: list[str]
    upload_max_bytes: int
    upload_part_bytes: int


class ActorRefView(StrictModel):
    kind: Literal["employee", "customer", "visitor", "system"]
    user_id: UUID | None = None
    visitor_session_id: UUID | None = None
    request_id: UUID


MeView.model_rebuild()
