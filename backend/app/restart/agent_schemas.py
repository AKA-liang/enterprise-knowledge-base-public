from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from app.restart.audit import aware
from app.restart.business_schemas import RecordQuery
from app.restart.file_schemas import UploadCreate
from app.restart.knowledge_schemas import SearchRequest
from app.restart.schemas import StrictModel
from app.restart.web_schemas import WebSearchCreate


class AgentTaskCreate(StrictModel):
    web_enabled: bool = False


class AgentTaskRef(StrictModel):
    task_id: UUID


class AgentSearch(AgentTaskRef):
    search: SearchRequest


class AgentRecords(AgentTaskRef):
    query: RecordQuery


class AgentFile(AgentTaskRef):
    document_id: UUID
    version_id: UUID


class AgentUploadStart(AgentTaskRef):
    upload: UploadCreate
    document_revision: int | None = Field(default=None, ge=1)


class AgentUploadPart(AgentTaskRef):
    upload_id: UUID
    number: int = Field(ge=1)
    data_base64: str = Field(max_length=6 * 1024 * 1024)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class AgentUploadComplete(AgentTaskRef):
    upload_id: UUID
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    candidate_revision: int = Field(ge=1)


class AgentWeb(AgentTaskRef):
    search: WebSearchCreate


class AgentInvocation(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    arguments: dict
    request_key: str | None = Field(default=None, min_length=8, max_length=128)


class AgentResult(StrictModel):
    name: str
    result: dict


class AgentCacheReceipt(StrictModel):
    id: UUID
    status: str
    cleanup_reason: str | None
    safe_error: str | None
    cleanup_attempts: int
    cleaned_at: datetime | None


class AgentTaskView(StrictModel):
    id: UUID
    caller_ref: str
    status: str
    web_enabled: bool
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    cleanup_complete: bool
    caches: list[AgentCacheReceipt]

    @field_validator("created_at", "expires_at", "ended_at")
    @classmethod
    def zoned(cls, value):
        return aware(value).astimezone(UTC) if value else None


class AgentConnection(StrictModel):
    protocol_version: str
    http_endpoint: str
    mcp_endpoint: str
    authentication: Literal["oidc", "dev"]
    task_ttl_seconds: int
    download_ttl_seconds: int
    calls_per_minute: int
    active_tasks: int
    tools: list[dict]


class RpcRequest(StrictModel):
    jsonrpc: Literal["2.0"]
    id: int | str | None = None
    method: str = Field(min_length=1, max_length=100)
    params: dict = Field(default_factory=dict)

    @field_validator("id", mode="before")
    @classmethod
    def valid_request_id(cls, value):
        if value is None or isinstance(value, bool):
            raise ValueError("Omit the ID for notifications; request IDs are strings or integers.")
        return value


class RpcResponse(StrictModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: int | str | None
    result: dict | None = None
    error: dict | None = None
