"""Provider-neutral streaming. Cancelling/closing the iterator closes its transport."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


def http_messages(turns: list[Turn]) -> list[dict[str, str]]:
    """The individually framed conversation messages sent by either HTTP adapter."""
    return [turn.model_dump() for turn in turns]


class Options(BaseModel):
    max_output_tokens: int = Field(default=4096, ge=1, le=128000)
    effort: str | None = None


class Usage(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None


@dataclass(frozen=True)
class Delta:
    text: str


@dataclass(frozen=True)
class Final:
    text: str
    stop_reason: str | None = None
    usage: Usage | None = None


class ModelError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(detail)


class ChatModel(Protocol):
    def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]: ...


async def complete(model: ChatModel, system: str, turns: list[Turn], options: Options) -> str:
    from contextlib import aclosing

    text = ""
    async with aclosing(model.stream(system, turns, options)) as events:
        async for event in events:
            if isinstance(event, Delta):
                text += event.text
            else:
                text = event.text
    return text


@dataclass(frozen=True)
class ImageInput:
    data: bytes
    media_type: Literal["image/png", "image/jpeg", "image/webp"] = "image/png"


async def complete_vision(
    model: Any,
    prompt: str,
    images: list[ImageInput],
    options: Options | None = None,
    *,
    system: str = "",
) -> str:
    if not hasattr(model, "read_images"):
        raise ModelError("model_unavailable", "Selected model does not support image inputs.")
    return await model.read_images(prompt, images, options or Options(), system=system)
