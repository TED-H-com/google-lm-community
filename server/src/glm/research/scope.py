"""Shared search selection and coverage in the HTTP and archive contracts."""

from typing import Any, Literal, Self

from pydantic import Field, model_serializer, model_validator

from glm.dto import DTO, RequestBody


class Selection(RequestBody):
    notebooks: list[str] | None = Field(default=None, min_length=1, max_length=64)
    scope: Literal["default", "all"] = "default"
    include_derived: bool = False
    include_curated: bool = True
    k: int = Field(default=12, ge=1, le=100)

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        slugs = self.notebooks or []
        if len(set(slugs)) != len(slugs) or any(
            not s or s.strip() != s or len(s) > 255 for s in slugs
        ):
            raise ValueError("Select unique notebook slugs")
        return self


class NotebookSearchStatus(DTO):
    notebook: str
    status: Literal["ok", "timeout", "unavailable", "skipped"]
    hits: int | None = None
    reason: Literal["on_request"] | None = None
    code: (
        Literal[
            "search_timeout",
            "notebook_unavailable",
            "notebook_configuration_unavailable",
            "search_failed",
        ]
        | None
    ) = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any):  # noqa: ANN202
        _ = handler(self)
        if self.status == "skipped":
            return {
                "notebook": self.notebook,
                "status": self.status,
                "reason": "on_request",
                "hits": 0,
            }
        if self.status == "ok":
            return {"notebook": self.notebook, "status": "ok", "hits": self.hits or 0}
        return {"notebook": self.notebook, "status": self.status, "code": self.code}


class Coverage(DTO):
    notebooks: list[NotebookSearchStatus]
    partial: bool
    unchecked: int
    fusion: dict[str, str | int]
