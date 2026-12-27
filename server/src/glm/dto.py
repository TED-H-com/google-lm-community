"""Shared repository and API contracts. Character offsets are Python Unicode code points."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, model_validator
from ulid import ULID


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


UTCDateTime = Annotated[
    datetime,
    AfterValidator(utc),
    PlainSerializer(
        lambda dt: utc(dt).isoformat().replace("+00:00", "Z"), return_type=str, when_used="json"
    ),
]
JsonObject = dict[str, Any]
Vector = list[float]
Provenance = Literal["original", "derived"]
CredentialKind = Literal["standard", "publisher"]
SourceStatus = Literal["pending", "processing", "ready", "failed", "archived"]
JobState = Literal["queued", "running", "succeeded", "failed", "cancelled"]


def new_id() -> str:
    """Generate a sortable 26-character ULID in the application."""
    return str(ULID())


def now() -> datetime:
    return datetime.now(UTC)


class DTO(BaseModel):
    model_config = ConfigDict(extra="ignore")


class RequestBody(DTO):
    """Closed request contracts; response/store projections keep their own policy."""

    model_config = ConfigDict(extra="forbid")


class Page[T](DTO):
    items: list[T]
    next_cursor: str | None = None


class Notebook(DTO):
    id: str
    title: str
    description: str | None = None
    icon: str | None = None
    settings: JsonObject = Field(default_factory=dict)
    created_at: UTCDateTime
    updated_at: UTCDateTime


class NotebookPatch(RequestBody):
    title: str | None = Field(default=None, min_length=1, max_length=400)
    description: str | None = None
    icon: str | None = Field(default=None, max_length=64)
    settings: JsonObject | None = None


class DatabaseInfo(DTO):
    federation: Literal["default", "on_request"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    cloud_state: str | None = None
    cloud_notice: str | None = None
    cloud_stop_reason: Literal["manual", "idle"] | None = None
    cloud_stops_at: UTCDateTime | None = None
    cloud_deletes_at: UTCDateTime | None = None
    slug: str
    state: Literal["ready", "needs_migration", "uninitialized", "unreachable"]
    title: str | None = None
    icon: str | None = None
    schema_version: int = 0
    error: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    duplicate_of: str | None = Field(default=None, exclude_if=lambda value: value is None)
    notebook_id: str | None = Field(default=None, exclude=True)


class BlobInfo(DTO):
    sha256: str
    byte_size: int
    media_type: str | None = None


class SourceCreate(DTO):
    kind: str = Field(min_length=1, max_length=24, pattern=r"^[a-z][a-z0-9_-]*$")
    title: str | None = Field(default=None, max_length=1000)
    provenance: Provenance = "original"
    origin_uri: str | None = None
    media_type: str | None = None
    enabled: bool = True
    metadata: JsonObject = Field(default_factory=dict)
    refresh_policy: JsonObject | None = None
    created_by: str | None = None


class PublisherAttribution(DTO):
    producer: str
    doc_key: str
    control: Literal["producer", "owner"]


class SourceApproval(DTO):
    version: int
    at: UTCDateTime
    by: str
    via: Literal["owner", "producer"]


class Source(SourceCreate):
    publisher: PublisherAttribution | None = None
    publisher_document_id: str | None = Field(default=None, exclude=True)
    approved: bool = False
    approval: SourceApproval | None = None
    approved_version: int | None = Field(default=None, exclude=True)
    approved_at: UTCDateTime | None = Field(default=None, exclude=True)
    approved_by: str | None = Field(default=None, exclude=True)
    approved_via: Literal["owner", "producer"] | None = Field(default=None, exclude=True)
    id: str
    status: SourceStatus
    status_detail: str | None = None
    current_version: int | None = None
    last_checked_at: UTCDateTime | None = None
    last_changed_at: UTCDateTime | None = None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    deleted_at: UTCDateTime | None = None

    @model_validator(mode="after")
    def _derive_approval(self) -> "Source":
        if self.approved_version is not None:
            if (
                self.provenance == "derived"
                and self.current_version is not None
                and self.approved_version == self.current_version
                and self.approved_at is not None
                and self.approved_by is not None
                and self.approved_via is not None
            ):
                self.approved = True
                self.approval = SourceApproval(
                    version=self.approved_version,
                    at=self.approved_at,
                    by=self.approved_by,
                    via=self.approved_via,
                )
            else:
                self.approved = False
                self.approval = None
        elif self.approval is not None:
            if (
                self.provenance == "derived"
                and self.current_version is not None
                and self.approval.version == self.current_version
            ):
                self.approved = True
                self.approved_version = self.approval.version
                self.approved_at = self.approval.at
                self.approved_by = self.approval.by
                self.approved_via = self.approval.via
            else:
                self.approved = False
                self.approval = None
        else:
            self.approved = False
            self.approval = None
        return self


class SourcePatch(DTO):
    title: str | None = Field(default=None, max_length=1000)
    origin_uri: str | None = None
    media_type: str | None = None
    enabled: bool | None = None
    metadata: JsonObject | None = None
    refresh_policy: JsonObject | None = None


class SourceFilters(DTO):
    kind: str | None = None
    status: SourceStatus | None = None
    provenance: Provenance | None = None
    enabled: bool | None = None


class ChunkInput(DTO):
    text_content: str
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    heading_path: str | None = None
    page_from: int | None = None
    page_to: int | None = None
    token_estimate: int | None = None
    anchor: JsonObject | None = None


class Chunk(ChunkInput):
    id: str
    source_id: str
    version: int
    ordinal: int
    is_current: bool
    source_title: str | None = None
    source_kind: str
    provenance: Provenance
    approved: bool = False


class VersionResult(DTO):
    source_id: str
    version: int
    changed: bool
    chunk_ids: list[str] = Field(default_factory=list)


class EmbeddingSet(DTO):
    id: str
    provider: str
    model: str
    dims: int
    distance: Literal["COSINE"] = "COSINE"
    params: JsonObject
    table_name: str
    lifecycle: Literal["ready", "dropping"] = "ready"
    is_active: bool
    created_at: UTCDateTime


class SearchHit(DTO):
    chunk: Chunk
    distance: float


class Job(DTO):
    waiting_for_worker: bool = False
    id: str
    kind: str
    payload: JsonObject
    state: JobState
    priority: int
    run_after: UTCDateTime
    attempts: int
    max_attempts: int
    locked_by: str | None = None
    lease_until: UTCDateTime | None = None
    progress: JsonObject
    result: JsonObject | None = None
    last_error: str | None = None
    dedupe_key: str | None = None
    created_by: str | None = None
    created_at: UTCDateTime
    started_at: UTCDateTime | None = None
    finished_at: UTCDateTime | None = None


class ScheduleSpec(RequestBody):
    """Exactly one of interval_seconds and daily_at (HH:MM); daily uses IANA timezone."""

    interval_seconds: int | None = Field(default=None, gt=0)
    daily_at: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    timezone: str = "UTC"


class StoredScheduleSpec(ScheduleSpec):
    """Persisted specs tolerate keys removed by later application versions."""

    model_config = ConfigDict(extra="ignore")


class Schedule(DTO):
    id: str
    kind: str
    name: str
    spec: StoredScheduleSpec
    payload: JsonObject
    enabled: bool
    next_run_at: UTCDateTime
    last_run_at: UTCDateTime | None = None
    last_job_id: str | None = None


class AccessToken(DTO):
    producer: str | None = None
    producer_id: str | None = Field(default=None, exclude=True)
    id: str
    name: str
    scopes: list[str]
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None = None
    expires_at: UTCDateTime | None = None
    revoked_at: UTCDateTime | None = None


class TokenCreate(RequestBody):
    producer: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=200)
    scopes: list[str] = Field(default_factory=lambda: ["read"])
    expires_at: UTCDateTime | None = None

    @model_validator(mode="after")
    def publisher_scope(self) -> "TokenCreate":
        if "ingest" in self.scopes:
            if self.scopes != ["ingest"] or self.producer is None:
                raise ValueError("ingest must be exclusive and requires a producer")
        elif self.producer is not None:
            raise ValueError("producer requires the ingest scope")
        return self


class CreatedToken(DTO):
    token: str
    record: AccessToken


class AuditEntry(DTO):
    id: str
    at: UTCDateTime
    actor: str
    action: str
    target_kind: str | None = None
    target_id: str | None = None
    detail: JsonObject


class StorageStats(DTO):
    bytes_by_category: dict[str, int]
    total_bytes: int
    quota_bytes: int
    sources_by_status: dict[str, int]
    chunks: int
    vectors: int
    models: list[str]


class Diagnosis(DTO):
    checks: dict[str, bool]
    details: dict[str, str]


class Problem(DTO):
    type: str = "about:blank"
    title: str
    status: int
    detail: str
    code: str


class InitRequest(RequestBody):
    title: str = Field(min_length=1, max_length=400)
    embedding: Literal["oracle_onnx", "fake"] = "oracle_onnx"


class Health(DTO):
    status: str = "ok"
