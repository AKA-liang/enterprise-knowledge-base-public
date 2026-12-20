from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.restart.schemas import OperationView, StrictModel

FORMATS = {
    "txt": "text/plain",
    "md": "text/markdown",
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}


class UploadCreate(StrictModel):
    document_id: UUID | None = None
    title: str = Field(min_length=1, max_length=512)
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    declared_format: str
    initial_processing_policy: bool | None = None

    @field_validator("filename")
    @classmethod
    def safe_filename(cls, value):
        if (
            value in {".", ".."}
            or any(c in value for c in "/\\:\r\n\x00")
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError("Use an original base filename.")
        return value

    @model_validator(mode="after")
    def valid_format(self):
        if (
            self.declared_format not in FORMATS
            or PurePosixPath(self.filename).suffix.lower() != "." + self.declared_format
        ):
            raise ValueError("Unsupported or mismatched declared format.")
        if (self.document_id is None) != (self.initial_processing_policy is not None):
            raise ValueError("Only new personal documents require an initial processing policy.")
        if not self.title.strip():
            raise ValueError("Provide a title.")
        return self


class DigestBody(StrictModel):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class PartFingerprint(DigestBody):
    size: int = Field(gt=0)


class CandidateRetry(StrictModel):
    stage: Literal["scan", "processing", "cleanup"]


class ContentRequest(StrictModel):
    document_id: UUID
    version_id: UUID
    purpose: Literal["preview", "download", "trace"]


class CandidateView(StrictModel):
    id: UUID
    document_id: UUID
    upload_id: UUID | None
    version_id: UUID | None
    generation_id: UUID | None = None
    title: str | None
    state: str
    revision: int
    scan_state: str
    scan_evidence_kind: str | None
    processing_state: str | None
    processing_evidence_kind: str | None
    safe_error: str | None
    cleanup_state: str
    allowed_actions: list[str]


class UploadView(StrictModel):
    id: UUID
    candidate_id: UUID
    document_id: UUID
    state: str
    size: int
    part_bytes: int
    received_parts: list[int]
    candidate_revision: int


class FileCommandResult(OperationView):
    candidate: CandidateView
    upload: UploadView | None = None


class ContentGrantView(StrictModel):
    grant_id: UUID
    content_url: str
    expires_at: datetime
