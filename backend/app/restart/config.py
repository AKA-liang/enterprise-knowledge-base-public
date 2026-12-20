from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]


class RestartSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RESTART_",
        env_file=ROOT.parent / ".env.restart",
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    database_url: SecretStr
    database_name: str = Field(default="rag_restart", pattern=r"^rag_restart(?:_[a-z0-9_]+)?$")
    instance_id: str = Field(default="rag-restart-local", pattern=r"^rag-restart-[a-z0-9-]+$")
    command_hmac_secret: SecretStr = Field(min_length=32)
    auth_mode: Literal["oidc", "dev"] = "oidc"
    oidc_issuer: str = "http://127.0.0.1:18082/realms/rag-restart"
    oidc_audience: str = "rag-restart-api"
    oidc_jwks_url: str = "http://127.0.0.1:18082/realms/rag-restart/protocol/openid-connect/certs"
    keycloak_base_url: str = "http://127.0.0.1:18082"
    keycloak_realm: str = "rag-restart"
    keycloak_admin_client_id: str = "rag-restart-admin"
    keycloak_admin_client_secret: SecretStr = SecretStr("")
    data_root: Path = ROOT.parent / "data" / "restart"
    control_root: Path | None = None
    backup_root: Path | None = None
    backup_keyring_file: Path | None = None
    native_profile_root: Path | None = None
    cors_origins: list[str] = ["http://127.0.0.1:5173", "http://localhost:5173"]
    # These defaults are for local development, not production capacity promises.
    public_window_seconds: int = Field(default=60, ge=1)
    public_requests_per_window: int = Field(default=120, ge=1)
    public_session_requests_per_window: int = Field(default=30, ge=1)
    public_concurrency: int = Field(default=8, ge=1)
    public_downloads_per_window: int = Field(default=10, ge=1)
    public_lease_seconds: int = Field(default=60, ge=1)
    visitor_session_seconds: int = Field(default=3600, ge=1)
    upload_max_bytes: int = Field(default=64 * 1024 * 1024, ge=1)
    upload_part_bytes: int = Field(default=4 * 1024 * 1024, ge=1)
    file_job_lease_seconds: int = Field(default=300, ge=10)
    content_grant_seconds: int = Field(default=300, ge=1, le=3600)
    scan_policy_revision: int = Field(default=1, ge=1)
    scanner_mode: Literal["unavailable", "clamav"] = "unavailable"
    scanner_host: str = "127.0.0.1"
    scanner_port: int = Field(default=3310, ge=1, le=65535)
    scanner_timeout_seconds: int = Field(default=30, ge=1, le=120)
    scanner_restricted_service: bool = False
    processor_mode: Literal["native", "unavailable"] = "native"
    parser_max_units: int = Field(default=20000, ge=1, le=200000)
    parser_max_text_chars: int = Field(default=4000000, ge=1000)
    parser_timeout_seconds: int = Field(default=120, ge=1, le=240)
    office_executable: Path | None = None
    ocr_mode: Literal["unavailable", "spark"] = "unavailable"
    ocr_reliable_threshold: float = Field(default=0.9, ge=0, le=1)
    ocr_base_url: str = ""
    ocr_api_key: SecretStr = SecretStr("")
    ocr_timeout_seconds: int = Field(default=45, ge=1, le=90)
    ocr_restricted_service: bool = False
    retrieval_mode: Literal["local", "spark"] = "local"
    retrieval_base_url: str = ""
    retrieval_api_key: SecretStr = SecretStr("")
    retrieval_timeout_seconds: int = Field(default=20, ge=1, le=60)
    retrieval_restricted_service: bool = False
    chat_base_url: str = ""
    chat_model: str = ""
    chat_api_key: SecretStr = SecretStr("")
    chat_timeout_seconds: int = Field(default=60, ge=1, le=120)
    chat_lease_seconds: int = Field(default=300, ge=10)
    chat_restricted_service: bool = False
    chat_max_evidence_chars: int = Field(default=16000, ge=1000, le=64000)
    search_page_size: int = Field(default=20, ge=1, le=50)
    web_provider_mode: Literal["unavailable", "deepseek", "verified_http"] = "unavailable"
    web_base_url: str = ""
    web_api_key: SecretStr = SecretStr("")
    web_provider_ref: str = Field(default="unconfigured", min_length=1, max_length=100)
    web_timeout_seconds: int = Field(default=30, ge=1, le=60)
    web_max_response_bytes: int = Field(default=4 * 1024 * 1024, ge=1000)
    web_result_limit: int = Field(default=5, ge=1, le=10)
    agent_task_ttl_seconds: int = Field(default=1800, ge=60, le=1800)
    agent_download_ttl_seconds: int = Field(default=300, ge=1, le=300)
    agent_calls_per_minute: int = Field(default=60, ge=1)
    agent_active_tasks: int = Field(default=3, ge=1)
    agent_client_ids: list[str] = ["rag-restart-agent"]
    agent_public_base_url: str = "http://127.0.0.1:8000"
    agent_restricted_service: bool = False
    agent_cache_root: Path | None = None

    @field_validator("ocr_mode", mode="before")
    @classmethod
    def retired_local_ocr(cls, value):
        # Retain old private env files without loading or reinstalling the retired
        # runtime. Native text/Office still work; image OCR needs an explicit GPU config.
        return "unavailable" if value == "paddle" else value

    @model_validator(mode="after")
    def validate_isolation(self):
        if self.chat_lease_seconds <= self.chat_timeout_seconds * 2:
            raise ValueError("Chat lease must exceed twice the model timeout.")
        if self.upload_part_bytes > self.upload_max_bytes:
            raise ValueError("Upload parts cannot exceed the file limit.")
        if self.file_job_lease_seconds <= self.scanner_timeout_seconds * 2:
            raise ValueError("File task lease must exceed twice the scanner timeout.")
        url = make_url(self.database_url.get_secret_value())
        if url.get_backend_name() == "sqlite":
            if self.environment != "test":
                raise ValueError("SQLite is only permitted for explicit restart tests.")
        elif url.get_backend_name() != "postgresql" or url.database != self.database_name:
            raise ValueError("The restart connection must match the explicit restart database.")
        if self.auth_mode == "dev" and self.environment not in {"local", "test"}:
            raise ValueError("Development identity is forbidden outside local/test environments.")
        if self.keycloak_realm in {"master", "rag"}:
            raise ValueError("Use a separate restart realm, never the legacy or master realm.")
        if self.environment in {"staging", "production"}:
            public_fields = {
                name for name in type(self).model_fields if name.startswith("public_")
            } | {
                "visitor_session_seconds",
                "upload_max_bytes",
                "upload_part_bytes",
                "file_job_lease_seconds",
                "content_grant_seconds",
                "scan_policy_revision",
                "scanner_mode",
                "scanner_host",
                "scanner_port",
                "scanner_timeout_seconds",
                "scanner_restricted_service",
            }
            if not public_fields <= self.model_fields_set:
                raise ValueError("Explicit deployment visitor/session limits are required.")
        return self

    @property
    def object_root(self) -> Path:
        return self.data_root.resolve() / self.instance_id / "objects"

    @property
    def native_root(self) -> Path:
        return (self.native_profile_root or self.data_root / "native").resolve() / self.instance_id

    @property
    def facts_root(self) -> Path:
        return (
            self.control_root or self.data_root.parent / "restart-control"
        ).resolve() / self.instance_id

    @property
    def backups_root(self) -> Path:
        return (
            self.backup_root or self.data_root.parent / "restart-backups"
        ).resolve() / self.instance_id

    @property
    def agent_files_root(self) -> Path:
        return (
            self.agent_cache_root or self.data_root / "agent-cache"
        ).resolve() / self.instance_id

    @property
    def queue_prefix(self) -> str:
        return f"{self.instance_id}."

    @property
    def cache_prefix(self) -> str:
        return f"{self.instance_id}:"

    @property
    def keycloak_admin_enabled(self) -> bool:
        return True
