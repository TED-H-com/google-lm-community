from typing import Any, Literal

from pydantic import (
    AliasChoices,
    Field,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
    model_serializer,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from glm.dto import DTO, Provenance, RequestBody, UTCDateTime
from glm.llm.base import Usage
from glm.research.scope import Coverage, Selection


class Thread(DTO):
    id: str
    title: str
    created_at: UTCDateTime
    updated_at: UTCDateTime
    message_count: int = 0
    last_message_preview: str | None = None


class ThreadCreate(RequestBody):
    title: str | None = Field(default=None, min_length=1, max_length=400)


class ThreadPatch(RequestBody):
    title: str = Field(min_length=1, max_length=400)


class Citation(DTO):
    notebook: str | None = Field(default=None, exclude_if=lambda v: v is None)
    notebook_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    marker: int
    chunk_id: str
    source_id: str
    source_title: str | None
    source_kind: str
    provenance: Provenance
    approved: bool = False
    version: int
    char_start: int
    char_end: int
    page_from: int | None
    page_to: int | None
    heading_path: str | None
    quote: str
    available: bool = True


class ModelRef(DTO):
    profile: str
    provider: str
    model: str


class AnswerWarning(DTO):
    code: str
    detail: str = Field(validation_alias=AliasChoices("detail", "text", "message"))
    marker: int | None = None


class CitationMarker(DTO):
    marker: int
    start: int
    end: int


class Message(DTO):
    id: str
    thread_id: str
    role: Literal["user", "assistant"]
    content: str = ""
    format: Literal["markdown", "page"] = "markdown"
    page: dict[str, Any] | None = None
    provenance: Provenance | None = None
    status: Literal["completed", "streaming", "failed", "cancelled"]
    coverage: Coverage | None = Field(default=None, exclude_if=lambda v: v is None)
    queries: list[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    selection: Selection | None = Field(default=None, exclude_if=lambda v: v is None)
    citations: list[Citation] = Field(default_factory=list)
    markers: list[CitationMarker] = Field(default_factory=list)
    evidence: Literal["grounded", "partial", "none"] | None = None
    support: Literal["original", "curated", "derived"] | None = None
    gap: str | None = None
    gap_code: Literal["insufficient_evidence", "derived_support"] | None = None
    suggestions: list[str] = Field(default_factory=list)
    model: ModelRef | None = None
    usage: Usage | None = None
    warnings: list[str] = Field(default_factory=list)
    warning_details: list[AnswerWarning] = Field(default_factory=list)
    error: dict[str, str] | None = None
    created_at: UTCDateTime

    def add_warning(self, code: str, text: str, *, marker: int | None = None) -> None:
        self.warnings.append(text)
        self.warning_details.append(AnswerWarning(code=code, detail=text, marker=marker))

    def model_post_init(self, __context: Any) -> None:
        if self.role == "assistant" and self.provenance is None:
            self.provenance = "derived"

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        result = handler(self)
        # Preserve the established Markdown wire shape for existing clients.
        for key in ("page", "provenance", "gap_code", "support"):
            if result.get(key) is None:
                result.pop(key, None)
        if not result.get("warning_details"):
            result.pop("warning_details", None)
        for item in result.get("warning_details") or []:
            if isinstance(item, dict) and item.get("marker") is None:
                item.pop("marker", None)
        # Spans are derived from content and citations. They are never stored.
        if not self.citations:
            result["markers"] = []
            return result
        from glm.answer.citations import find_markers

        valid = {item.marker for item in self.citations}
        result["markers"] = [
            {"marker": span.marker, "start": span.start, "end": span.end}
            for span in find_markers(self.content, valid=valid)
        ]
        return result

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        if core_schema.get("serialization"):
            core_schema = {k: v for k, v in core_schema.items() if k != "serialization"}  # type: ignore[assignment]
        return handler(core_schema)


class MessageRequest(RequestBody):
    content: str = Field(min_length=1, max_length=16000)
    model: str | None = None
    source_ids: list[str] | None = Field(default=None, max_length=500)
    context_mode: Literal["auto", "retrieval", "full"] = "auto"
    format: Literal["markdown", "page", "auto"] = "markdown"
    stream: bool = True


class AskRequest(RequestBody):
    question: str = Field(min_length=1, max_length=16000)
    model: str | None = None
    source_ids: list[str] | None = Field(default=None, max_length=500)
    context_mode: Literal["auto", "retrieval", "full"] = "auto"
    format: Literal["markdown", "page", "auto"] = "markdown"
    thread_id: str | None = None


class Exchange(DTO):
    user_message: Message
    assistant_message: Message


class AskResult(DTO):
    thread_id: str
    message: Message


class NoteResult(DTO):
    source_id: str
    job_id: str
