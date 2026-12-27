"""Platform-neutral contracts. Identifiers and input sizes are bounded before persistence."""

import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from glm.dto import DTO, RequestBody, UTCDateTime

Role = Literal["reader", "writer"]
Language = Literal["en", "zh-Hant"]


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=1024)
    filename: str = Field(default="attachment", max_length=240)
    media_type: str = Field(default="application/octet-stream", max_length=100)
    size: int | None = Field(default=None, ge=0)
    url: str | None = Field(default=None, max_length=4096)

    @field_validator("filename", mode="before")
    @classmethod
    def _clean_filename(cls, value: Any) -> str:
        if not isinstance(value, str):
            return "attachment"
        cleaned = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", value.strip()).strip("._ ")
        if not cleaned:
            return "attachment"
        if len(cleaned) > 240:
            dot = cleaned.rfind(".")
            if 0 < len(cleaned) - dot <= 16:
                ext = cleaned[dot:]
                cleaned = cleaned[: 240 - len(ext)] + ext
            else:
                cleaned = cleaned[:240]
        return cleaned

    @field_validator("media_type", mode="before")
    @classmethod
    def _clean_media_type(cls, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            return "application/octet-stream"
        return value.strip()[:100]


class Inbound(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=200)
    chat: str = Field(min_length=1, max_length=100)
    user: str = Field(default="", max_length=200)
    text: str = Field(default="", max_length=16000)
    title: str = Field(default="", max_length=240)
    language: Language = "en"
    group: bool = False
    addressed: bool = True
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    reply_token: str | None = Field(default=None, max_length=1024)
    callback_query_id: str | None = Field(default=None, max_length=200)
    timestamp: float | None = None


class Binding(DTO):
    id: str
    account: str
    channel: str
    chat_id: str
    chat_title: str
    role: Role
    language: Language
    selected_at: UTCDateTime
    deselected_at: UTCDateTime | None = None
    last_activity: UTCDateTime | None
    deliverable: bool
    thread_id: str | None
    model_profile: str | None
    revoked_at: UTCDateTime | None
    active_job: str | None

    @property
    def is_selected(self) -> bool:
        return self.revoked_at is None and self.deselected_at is None


class PairRequest(RequestBody):
    account: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    role: Role = "reader"
    ttl_seconds: int = Field(default=900, ge=60, le=86400)


class PairCode(DTO):
    code: str
    message: str
    expires_at: UTCDateTime


class BindRequest(PairRequest):
    chat: str = Field(min_length=1, max_length=100)
    title: str = Field(default="", max_length=240)
    language: Language = "en"


class BindingPatch(RequestBody):
    role: Role


class Notification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(default="all", min_length=1, max_length=26)
    kind: str = Field(default="test", min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_.-]+$")
    title: str = Field(default="", max_length=1200)
    body_markdown: str = Field(default="", max_length=100000)
    link: str | None = Field(default=None, max_length=4096)
    source_id: str | None = Field(default=None, max_length=26)
    artifact_id: str | None = Field(default=None, max_length=26)


@dataclass(frozen=True)
class Capabilities:
    max_length: int
    edits: bool = False
    markup: Literal["plain", "html", "discord"] = "plain"
    max_file_bytes: int = 20 * 1024 * 1024
    edit_interval: float = 1.2


class DeliveryError(Exception):
    def __init__(self, code: str, *, permanent: bool = False, retry_after: float = 0) -> None:
        super().__init__(code)
        self.permanent, self.retry_after = permanent, retry_after


class NotebookUnavailableError(Exception):
    """Raised when notebook databases cannot be reached to route or store an update."""

    def __init__(self, detail: str, language: str | None = None, *, retry_after: float = 0) -> None:
        super().__init__(detail)
        self.language = language
        self.retry_after = retry_after


class Channel(Protocol):
    capabilities: Capabilities

    def receive(self, payload: dict[str, Any]) -> list[Inbound]: ...

    async def send(self, event: Inbound, text: str, *, suggestions: list[str], key: str) -> str: ...

    async def edit(
        self,
        event: Inbound,
        message_id: str,
        text: str,
        *,
        suggestions: list[str] | None = None,
        key: str = "",
    ) -> None: ...

    async def typing(self, event: Inbound) -> None: ...

    async def download(self, attachment: Attachment) -> bytes: ...

    async def check(self) -> dict[str, Any]: ...
