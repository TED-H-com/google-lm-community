from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from glm.answer.types import Citation
from glm.dto import DTO, RequestBody, ScheduleSpec, StoredScheduleSpec, UTCDateTime

StudioKindId = Literal[
    "briefing",
    "study_guide",
    "faq",
    "timeline",
    "mind_map",
    "flashcards",
    "quiz",
    "comparison",
    "extraction",
    "custom",
    "audio_overview",
]


class Host(RequestBody):
    name: str = Field(min_length=1, max_length=60)
    voice: str | None = Field(default=None, max_length=100)


class Parameters(RequestBody):
    source_ids: list[str] | None = Field(default=None, max_length=500)
    length: Literal["short", "standard", "long"] = "standard"
    focus: str = Field(default="", max_length=4000)
    audience: str = Field(default="", max_length=1000)
    model: str | None = None
    instruction: str = Field(default="", max_length=8000)
    template_id: str | None = None
    things: list[str] = Field(default_factory=list, max_length=12)
    dimensions: list[str] = Field(default_factory=list, max_length=12)
    fields: list[str] = Field(default_factory=list, max_length=12)
    speech_profile: str | None = None
    hosts: list[Host] = Field(
        default_factory=lambda: [Host(name="Alex"), Host(name="Jamie")],
        min_length=2,
        max_length=2,
    )
    tone: str = Field(default="curious and clear", max_length=200)
    pronunciation: dict[str, str] = Field(default_factory=dict, max_length=50)
    changed_since: UTCDateTime | None = None
    notify: bool = False
    schedule_name: str | None = None
    duration_minutes: float | None = Field(default=None, ge=1, le=30)

    @field_validator("fields")
    @classmethod
    def extraction_fields(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value or len(value) > 80 for value in cleaned):
            raise ValueError("Extraction field names must contain 1–80 characters")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Extraction field names must be unique")
        return cleaned


class Create(RequestBody):
    kind: StudioKindId
    title: str | None = Field(default=None, max_length=400)
    language: Literal["en", "zh-Hant"] | None = None
    parameters: Parameters = Field(default_factory=Parameters)

    @model_validator(mode="after")
    def extraction_columns(self) -> "Create":
        if self.kind == "extraction" and not self.parameters.fields:
            raise ValueError("Specify extraction fields / 請指定抽取欄位")
        return self


class Regenerate(RequestBody):
    kind: StudioKindId | None = None
    title: str | None = Field(default=None, max_length=400)
    language: Literal["en", "zh-Hant"] | None = None
    parameters: Parameters | None = None


class SchedulePatch(RequestBody):
    enabled: bool


class ReferenceQuote(DTO):
    marker: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=2000)


class Unit(DTO):
    """One factual unit. Every field in it is supported by the same passage references."""

    text: str = Field(min_length=1, max_length=12000)
    provenance: Literal["derived"] = "derived"
    refs: list[int] = Field(default_factory=list, max_length=100)
    quotes: list[ReferenceQuote] = Field(default_factory=list, max_length=100)
    question: str | None = Field(default=None, max_length=2000)
    choices: list[str] | None = Field(default=None, min_length=2, max_length=6)
    correct: int | None = Field(default=None, ge=0, le=5)
    date: str | None = Field(default=None, max_length=100)
    subject: str | None = Field(default=None, max_length=300)
    dimension: str | None = Field(default=None, max_length=300)
    speaker: Literal[1, 2] | None = None
    unverified: bool | None = None
    unverified_reason: str | None = Field(default=None, max_length=500)
    children: list["Unit"] = Field(default_factory=list, max_length=30)

    @model_validator(mode="before")
    @classmethod
    def normalize_refs_and_quotes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        raw_refs = out.get("refs")
        raw_quotes = list(out.get("quotes") or []) if isinstance(out.get("quotes"), list) else []
        if isinstance(raw_refs, list):
            clean_refs: list[int] = []
            for item in raw_refs:
                if isinstance(item, dict) and isinstance(
                    item.get("marker") or item.get("ref"), int
                ):
                    marker = int(item.get("marker") or item["ref"])
                    clean_refs.append(marker)
                    q = item.get("quote")
                    if isinstance(q, str) and q.strip():
                        raw_quotes.append({"marker": marker, "quote": q.strip()})
                elif isinstance(item, int) and not isinstance(item, bool):
                    clean_refs.append(item)
            out["refs"] = clean_refs
        single_quote = out.pop("quote", None)
        if isinstance(single_quote, str) and single_quote.strip() and not raw_quotes:
            for r in out.get("refs") or []:
                if isinstance(r, int):
                    raw_quotes.append({"marker": r, "quote": single_quote.strip()})
        if raw_quotes:
            norm_quotes: list[Any] = []
            for q_item in raw_quotes:
                if (
                    isinstance(q_item, dict)
                    and "marker" not in q_item
                    and isinstance(q_item.get("ref"), int)
                ):
                    q_copy = dict(q_item)
                    q_copy["marker"] = q_copy.pop("ref")
                    norm_quotes.append(q_copy)
                else:
                    norm_quotes.append(q_item)
            out["quotes"] = norm_quotes
        return out

    @model_validator(mode="after")
    def correct_choice(self) -> "Unit":
        if self.correct is not None and (not self.choices or self.correct >= len(self.choices)):
            raise ValueError("correct must index choices")
        return self


class Template(RequestBody):
    title: str = Field(min_length=1, max_length=400)
    instruction: str = Field(min_length=1, max_length=8000)


class ScheduleBody(RequestBody):
    name: str = Field(min_length=1, max_length=100)
    spec: ScheduleSpec
    weekday: int | None = Field(default=None, ge=0, le=6)
    changed_only: bool = True
    enabled: bool = True

    @model_validator(mode="after")
    def valid_timezone(self) -> "ScheduleBody":
        try:
            ZoneInfo(self.spec.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Use an IANA timezone such as Asia/Taipei") from exc
        return self


class StudioKind(DTO):
    id: StudioKindId
    labels: dict[str, str]
    view: str
    parameters: dict[str, Any]


class StudioKindList(DTO):
    items: list[StudioKind]
    next_cursor: str | None = None


class StudioSourceOption(DTO):
    id: str
    title: str | None = None
    kind: str | None = None
    current_version: int | None = None
    updated_at: UTCDateTime | None = None


class StudioSourceOptionList(DTO):
    items: list[StudioSourceOption]
    next_cursor: str | None = None


class StudioTemplateView(DTO):
    id: str
    title: str
    instruction: str
    created_at: UTCDateTime | None = None
    updated_at: UTCDateTime | None = None


class StudioTemplateList(DTO):
    items: list[StudioTemplateView]
    next_cursor: str | None = None


class StudioEstimate(DTO):
    source_count: int
    passage_count: int
    source_tokens: int
    model: str
    reducer_model: str | None = None
    source_basis: Literal["originals", "guides"]
    map_calls: int
    section_calls: int
    estimated_calls: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    estimated_total_tokens: int
    total_budget: int
    within_budget: bool
    estimated_speech_minutes: float
    estimated_speech_characters: int


class StudioAccounting(DTO):
    profile: str | None = None
    reducer_profile: str | None = None
    provider: str | None = None
    source_basis: Literal["originals", "guides"] | None = None
    mapped_groups: int | None = None
    source_count: int | None = None
    dropped_units: int | None = None
    unverified_units: int | None = None
    verified_refs_first_attempt: int | None = None
    verified_refs_after_repair: int | None = None
    budget_tokens: int | None = None
    context_budget: int | None = None
    output_budget: int | None = None
    total_budget: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    generation_seconds: float | None = None
    attempt_seconds: float | None = None


class StudioScheduleLastArtifact(DTO):
    id: str
    state: str
    last_error: str | None = None
    accounting: StudioAccounting | None = None
    created_at: UTCDateTime | None = None
    updated_at: UTCDateTime | None = None


class StudioScheduleRequest(DTO):
    kind: StudioKindId | None = None
    title: str | None = None
    language: str | None = None
    parameters: dict[str, Any] | None = None


class StudioScheduleView(DTO):
    id: str
    name: str
    schedule_name: str | None = None
    artifact_id: str | None = None
    enabled: bool
    paused_reason: str | None = None
    consecutive_failures: int = 0
    spec: StoredScheduleSpec
    weekday: int | None = None
    timezone: str
    changed_only: bool = True
    request: StudioScheduleRequest
    last_run_at: UTCDateTime | None = None
    next_run_at: UTCDateTime | None = None
    created_at: UTCDateTime | None = None
    updated_at: UTCDateTime | None = None
    last_artifact: StudioScheduleLastArtifact | None = None


class StudioScheduleList(DTO):
    items: list[StudioScheduleView]
    next_cursor: str | None = None


class StudioFeedToken(DTO):
    url: str


class StudioProgress(DTO):
    fraction: float | None = None
    stage: str | None = None


class StudioSummary(DTO):
    id: str
    kind: StudioKindId
    title: str
    language: Literal["en", "zh-Hant"] = "en"
    provenance: Literal["derived"] = "derived"
    state: str
    progress: StudioProgress | None
    last_error: str | None = None
    job_id: str | None = None
    note_source_id: str | None = None
    created_by: str | None = None
    created_at: UTCDateTime | None = None
    updated_at: UTCDateTime | None = None
    completed_at: UTCDateTime | None = None


class StudioSummaryList(DTO):
    items: list[StudioSummary]
    next_cursor: str | None = None


class StudioAudioChapter(DTO):
    title: str
    start: float


class StudioAudioTranscriptTurn(DTO):
    provenance: Literal["derived"] = "derived"
    name: str
    text: str
    refs: list[int]
    start: float
    end: float
    unverified: bool | None = None
    unverified_reason: str | None = None


class StudioAudioInfo(DTO):
    enabled: bool
    reason: str | None = None
    provider: str | None = None
    duration: float | None = None
    bytes: int | None = None
    chapters: list[StudioAudioChapter] | None = None
    transcript: list[StudioAudioTranscriptTurn] | None = None


class StudioSection(DTO):
    id: str
    title: str | None = None
    units: list[Unit]
    source_basis: Literal["originals", "guides"] | None = None
    original_passages: int | None = None
    guide_units: int | None = None


class ExtractedCell(DTO):
    field: str
    value: str | None = None
    refs: list[int] = Field(default_factory=list)


class ExtractedRow(DTO):
    source_id: str
    source_title: str
    cells: list[ExtractedCell]
    incomplete_fields: list[str] = Field(default_factory=list)


class StudioContent(DTO):
    view: str | None = None
    sections: list[StudioSection] = Field(default_factory=list)
    outline: list[Unit] | None = None
    audio: StudioAudioInfo | None = None
    table: list[ExtractedRow] | None = None


class StudioArtifact(StudioSummary):
    parameters: Parameters
    schedules: list[str] = Field(default_factory=list)
    content: StudioContent
    markdown: str | None = ""
    citations: list[Citation] = Field(default_factory=list)
    accounting: StudioAccounting
    parts: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("parameters", mode="before")
    @classmethod
    def stored_parameters(cls, value: Any) -> Parameters:
        # The override also covers nested Host rows; Create remains strict.
        return Parameters.model_validate(value, extra="ignore")


class StudioSavedNote(DTO):
    source_id: str
    job_id: str | None = None
    duplicate: bool = False
