from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from glm.dto import (
    DTO,
    Job,
    JsonObject,
    Provenance,
    RequestBody,
    Source,
    SourceApproval,
    UTCDateTime,
)


class SourceBody(RequestBody):
    kind: Literal["url", "text", "note"]
    url: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=1000)
    text: str | None = None
    media_type: Literal["text/plain", "text/markdown"] = "text/markdown"
    provenance: Provenance = "original"

    @model_validator(mode="after")
    def required_content(self) -> "SourceBody":
        if self.kind == "url" and not self.url:
            raise ValueError("url is required for URL sources")
        if self.kind != "url" and self.text is None:
            raise ValueError("text is required for text and note sources")
        return self


class EditBody(RequestBody):
    base_version: int | None = Field(default=None, ge=0)
    base_revision: str | None = Field(default=None, max_length=64)
    text: str
    title: str | None = Field(default=None, max_length=1000)


class PatchBody(RequestBody):
    title: str | None = Field(default=None, max_length=1000)
    enabled: bool | None = None
    refresh_policy: JsonObject | None = None
    metadata: JsonObject | None = None


class ApproveBody(RequestBody):
    version: int = Field(strict=True, ge=1, le=9999999999)


class SourceStats(DTO):
    char_count: int = 0
    token_estimate: int = 0
    chunk_count: int = 0
    raw_bytes: int = 0


class ActiveJob(DTO):
    id: str
    state: str
    progress: JsonObject


class SourceView(Source):
    deleted_at: UTCDateTime | None = Field(default=None, exclude=True)
    stats: SourceStats
    job: ActiveJob | None = None


class CreatedSource(DTO):
    source: SourceView
    job: Job | None
    duplicate: bool = False


class ChunkView(DTO):
    id: str
    source_id: str
    version: int
    ordinal: int
    is_current: bool
    approved: bool = False
    text: str
    heading_path: str | None = None
    page_from: int | None = None
    page_to: int | None = None
    char_start: int
    char_end: int
    token_estimate: int | None = None


class VersionView(DTO):
    version: int
    content_sha256: str
    extractor: str | None
    char_count: int
    token_estimate: int | None
    created_at: UTCDateTime
    raw_released_at: UTCDateTime | None = None
    is_current: bool


class ContentStructure(BaseModel):
    model_config = ConfigDict(extra="allow")

    format: Literal["markdown", "plain"] | None = None
    open_fence: str | None = None
    starts_mid_line: bool | None = None
    ends_mid_line: bool | None = None


class ContentView(DTO):
    source_id: str
    version: int
    start: int
    end: int
    total_chars: int
    text: str
    structure: ContentStructure | None


class ChunkSource(DTO):
    id: str
    title: str | None
    kind: str
    provenance: Provenance
    approved: bool = False
    approval: SourceApproval | None = None
    origin_uri: str | None
    media_type: str | None


class ChunkDetail(DTO):
    chunk: ChunkView
    before: list[ChunkView]
    after: list[ChunkView]
    source: ChunkSource
