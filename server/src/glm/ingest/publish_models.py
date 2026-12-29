"""Content declarations and safe publisher projections; never source/job DTOs."""

import hashlib
import json
import math
import re
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    Field,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from glm.dto import DTO, JsonObject, Provenance, RequestBody

Revision = Annotated[int, Field(strict=True, ge=1, le=9999999999)]
FailureCode = Literal[
    "input_too_large",
    "unsupported_media",
    "extraction_failed",
    "processing_failed",
    "cancelled",
    "owner_modified",
    "owner_deleted",
]


class Declaration(RequestBody):
    expected_version: Revision | None
    provenance: Provenance
    title: str = Field(min_length=1, max_length=1000)
    media_type: str = Field(min_length=1, max_length=255)
    origin_url: str | None = Field(default=None, max_length=2000)
    producer_metadata: JsonObject = Field(default_factory=dict)
    approved: bool = Field(default=False, strict=True)

    @field_validator("title")
    @classmethod
    def title_bytes(cls, value: str) -> str:
        if not value.strip() or len(value.encode()) > 4000:
            raise ValueError("Title must be nonempty and at most 4000 UTF-8 bytes")
        return value.strip()

    @field_validator("media_type")
    @classmethod
    def mime(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", value):
            raise ValueError("Expected a MIME type without parameters")
        return value.lower()

    @field_validator("origin_url")
    @classmethod
    def origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or len(value.encode()) > 4000
            or any(ord(c) < 33 for c in value)
            or "\\" in value
        ):
            raise ValueError(
                "origin_url must be a public identifier using HTTP(S), without credentials"
            )
        _ = url.port
        return value

    @field_validator("producer_metadata")
    @classmethod
    def bounded_metadata(cls, value: JsonObject) -> JsonObject:
        keys = 0

        def visit(item: object, depth: int) -> None:
            nonlocal keys
            if depth > 4:
                raise ValueError("Producer metadata exceeds depth 4")
            if isinstance(item, dict):
                keys += len(item)
                for child in item.values():
                    visit(child, depth + 1)
            elif isinstance(item, list):
                for child in item:
                    visit(child, depth + 1)
            elif isinstance(item, float) and not math.isfinite(item):
                raise ValueError("Producer metadata must be finite JSON")

        visit(value, 0)
        if keys > 64 or len(canonical(value)) > 4096:
            raise ValueError("Producer metadata exceeds 64 keys or 4096 UTF-8 bytes")
        return value

    def stored(self, kind: str) -> JsonObject:
        exclude = {"expected_version"} if self.approved else {"expected_version", "approved"}
        return {"kind": kind, **self.model_dump(exclude=exclude)}

    def fingerprint(self, kind: str, raw_sha256: str) -> str:
        return hashlib.sha256(
            canonical({**self.stored(kind), "raw_sha256": raw_sha256})
        ).hexdigest()


class TextDeclaration(Declaration):
    text: str

    @model_validator(mode="after")
    def markdown(self) -> Self:
        if self.media_type != "text/markdown":
            raise ValueError("Text publishing requires text/markdown")
        return self

    def stored(self, kind: str) -> JsonObject:
        exclude = (
            {"expected_version", "text"}
            if self.approved
            else {"expected_version", "text", "approved"}
        )
        return {"kind": kind, **self.model_dump(exclude=exclude)}


def canonical(value: JsonObject) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


class EvidenceIdentity(DTO):
    content_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    chars: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)


class Receipt(EvidenceIdentity):
    receipt: str
    version: int
    accepted: Literal[True] = True


class Failure(DTO):
    code: FailureCode


class Status(EvidenceIdentity):
    receipt: str
    version: int
    state: Literal["queued", "processing", "ready", "failed", "cancelled", "retracted", "blocked"]
    failure: Failure | None = None
    owner_changed: Annotated[
        Literal[True] | None, WithJsonSchema({"type": "boolean", "const": True})
    ] = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        result = handler(self)
        if result.get("owner_changed") is None:
            result.pop("owner_changed", None)
        return result

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        if core_schema.get("serialization"):
            core_schema = {k: v for k, v in core_schema.items() if k != "serialization"}  # type: ignore[assignment]
        return handler(core_schema)


class CurrentStatus(Status):
    approved: bool


class DocumentStatus(CurrentStatus):
    doc_key: str


class ProducerInfo(DTO):
    name: str
    can_attest: bool
    restore_id: str | None = None
