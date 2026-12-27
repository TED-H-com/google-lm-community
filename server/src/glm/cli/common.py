"""CLI output and registry lifetime helpers."""

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import typer
from fastapi.encoders import jsonable_encoder

from glm.db.registry import DatabaseRegistry
from glm.db.sql import SESSION_LIMIT_MESSAGE, session_limit
from glm.jobs.worker import HandlerDidNotStop


def output(value: Any) -> None:
    typer.echo(json.dumps(jsonable_encoder(value), ensure_ascii=False, indent=2))


def run(operation: Callable[[DatabaseRegistry], Awaitable[Any]]) -> None:
    async def invoke() -> Any:
        reg = DatabaseRegistry()
        try:
            return await operation(reg)
        except HandlerDidNotStop as exc:
            typer.echo(f"Error: {exc}", err=True)
            os._exit(1)
        finally:
            await reg.close()

    try:
        result = asyncio.run(invoke())
        if result is not None:
            output(result)
    except BrokenPipeError:
        # The interpreter flushes stdout again at shutdown, even after a failed write.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        raise typer.Exit(141) from None
    except Exception as exc:
        message = SESSION_LIMIT_MESSAGE if session_limit(exc) else str(exc)
        typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(1) from exc
