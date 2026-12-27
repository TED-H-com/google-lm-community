from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class TextPart(BaseModel):
    type: Literal["text"]
    text: str = Field(max_length=64000)


class ChatMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[TextPart]

    def text(self) -> str:
        return (
            self.content
            if isinstance(self.content, str)
            else "\n".join(p.text for p in self.content)
        )


class StreamOptions(BaseModel):
    include_usage: bool = False


class CompletionRequest(BaseModel):
    model: str = Field(min_length=1, max_length=400)
    messages: list[ChatMessage] = Field(min_length=1, max_length=100)
    stream: bool = False
    stream_options: StreamOptions | None = None
    user: str | None = Field(default=None, min_length=1, max_length=1000)
    n: Literal[1] = 1
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    # Common provider hints are accepted; notebook profiles govern generation parameters.
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = None

    @model_validator(mode="after")
    def bounded(self) -> "CompletionRequest":
        if sum(len(m.text()) for m in self.messages) > 256000:
            raise ValueError("Conversation exceeds 256000 characters")
        if not any(m.role == "user" and m.text().strip() for m in self.messages):
            raise ValueError("A nonempty user question is required")
        if self.tool_choice not in (None, "auto", "none"):
            raise ValueError("Notebook completions do not execute client tools")
        return self
