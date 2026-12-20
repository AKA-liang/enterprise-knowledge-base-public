"""Version-bound source positions and projected, never raw, answer content."""

import math
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.restart.business_schemas import RecordView
from app.restart.schemas import StrictModel
from app.restart.web_schemas import WebResultView


class SourceAnchor(StrictModel):
    schema_version: Literal[1] = 1
    document_id: UUID
    version_id: UUID
    kind: Literal["pdf_page", "slide", "paragraph", "spreadsheet", "image_region"]
    page: int | None = Field(default=None, ge=1)
    slide: int | None = Field(default=None, ge=1)
    paragraph_start: int | None = Field(default=None, ge=1)
    paragraph_end: int | None = Field(default=None, ge=1)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    block_path: str | None = None
    sheet: str | None = None
    row_start: int | None = Field(default=None, ge=1)
    row_end: int | None = Field(default=None, ge=1)
    column_start: int | None = Field(default=None, ge=1)
    column_end: int | None = Field(default=None, ge=1)
    cell_range: str | None = None
    image_ref: str | None = None
    image_width: int | None = Field(default=None, ge=1)
    image_height: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None
    rotation: int = 0
    preview_scale: float = Field(default=1, gt=0)

    @model_validator(mode="after")
    def positions(self):
        required = {
            "pdf_page": [self.page],
            "slide": [self.slide],
            "paragraph": [self.paragraph_start, self.paragraph_end],
            "spreadsheet": [
                self.sheet,
                self.row_start,
                self.row_end,
                self.column_start,
                self.column_end,
                self.cell_range,
            ],
            "image_region": [self.image_ref, self.image_width, self.image_height, self.bbox],
        }[self.kind]
        if any(v is None or v == "" for v in required):
            raise ValueError("Required original positions are missing.")
        for start, end in [
            (self.paragraph_start, self.paragraph_end),
            (self.line_start, self.line_end),
            (self.row_start, self.row_end),
            (self.column_start, self.column_end),
        ]:
            if start is not None and end is not None and end < start:
                raise ValueError("Invalid source range.")
        if self.bbox:
            x1, y1, x2, y2 = self.bbox
            if not all(math.isfinite(v) for v in self.bbox) or not (0 <= x1 < x2 and 0 <= y1 < y2):
                raise ValueError("Invalid original region.")
            if self.image_width and (x2 > self.image_width or y2 > self.image_height):
                raise ValueError("Region exceeds the original image.")
        return self


class Selection(StrictModel):
    mode: Literal["authorized", "documents"] = "authorized"
    document_ids: list[UUID] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def selected(self):
        if (self.mode == "documents") != bool(self.document_ids):
            raise ValueError(
                "Explicit selection requires documents; authorized selection has no IDs."
            )
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("Duplicate selection.")
        return self


class SearchRequest(StrictModel):
    query: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    match_mode: Literal["filename", "keyword", "natural"] = "natural"
    selection: Selection = Field(default_factory=Selection)
    cursor: str | None = None


class SearchHit(StrictModel):
    document_id: UUID
    version_id: UUID
    generation_id: UUID
    chunk_id: UUID | None
    title: str
    filename: str
    text: str
    quality: Literal["reliable", "uncertain"]
    anchor: SourceAnchor | None
    table_data: dict | None = None
    source_sync: dict | None = None
    web_source: dict | None = None


class SearchPage(StrictModel):
    items: list[SearchHit]
    next_cursor: str | None = None
    retrieval_profile: str = "local-char-bm25-v1"
    retrieval_status: Literal["local", "ready", "partial", "unavailable", "restricted"] = "local"


class SourcePreview(StrictModel):
    source: SearchHit
    image_url: str | None = None
    original_url: str


class WebChoice(StrictModel):
    enabled: bool = False
    keywords: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def explicit(self):
        if not self.enabled and self.keywords:
            raise ValueError("Keywords require explicit web opt-in.")
        return self


class ChatCreate(StrictModel):
    question: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    conversation_id: UUID | None = None
    scope: Literal["auto", "documents", "business"] = "auto"
    selection: Selection = Field(default_factory=Selection)
    web: WebChoice = Field(default_factory=WebChoice)


class CitationView(StrictModel):
    citation_id: UUID
    source_kind: Literal["document", "business", "web"] = "document"
    visibility: Literal["visible", "restricted", "cleared"]
    document_id: UUID | None = None
    version_id: UUID | None = None
    title: str | None = None
    text: str | None = None
    anchor: SourceAnchor | None = None
    table_data: dict | None = None
    newer_version_available: bool | None = None
    record_ref: UUID | None = None
    business_record: RecordView | None = None
    web_result: WebResultView | None = None
    web_source: dict | None = None


class SegmentView(StrictModel):
    segment_id: UUID
    kind: Literal["summary", "excerpt"]
    text: str | None = None
    source_refs: list[UUID]
    visibility: Literal["visible", "hidden", "cleared"]
    reason_code: str | None = None


class ChatRunView(StrictModel):
    run_id: UUID
    message_id: UUID
    conversation_id: UUID
    status: str
    safe_error: str | None
    question: str | None
    segments: list[SegmentView] = Field(default_factory=list)
    citations: list[CitationView] = Field(default_factory=list)


class ConversationRef(StrictModel):
    id: UUID


class ConversationView(ConversationRef):
    messages: list[ChatRunView]
