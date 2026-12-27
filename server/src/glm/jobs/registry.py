"""Decorate async handlers; importing glm.jobs.handlers.* discovers additions automatically."""

from collections.abc import Callable, Coroutine
from typing import Any

from glm.discovery import modules
from glm.dto import JsonObject
from glm.jobs.context import JobContext

Handler = Callable[[JobContext, JsonObject], Coroutine[Any, Any, JsonObject]]
_HANDLERS: dict[str, Handler] = {}


def job_handler(kind: str) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        if kind in _HANDLERS and _HANDLERS[kind] is not handler:
            raise ValueError(f"Duplicate job handler: {kind}")
        _HANDLERS[kind] = handler
        return handler

    return register


def discover() -> dict[str, Handler]:
    modules("glm.jobs.handlers")
    return _HANDLERS.copy()
