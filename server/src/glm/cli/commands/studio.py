"""CLI commands use the same store and enqueue seam as the HTTP API."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from glm.cli.common import output, run
from glm.cli.notebook_file import OVERWRITE_HELP, write_notebook_file
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.store import studio
from glm.studio import render, speech
from glm.studio.registry import kinds as discover
from glm.studio.service import estimate_generation
from glm.studio.types import Create, Parameters

name = "studio"
app = typer.Typer(help="Generate and export grounded, derived study material.")


@app.command()
def kinds() -> None:
    output({"items": [{"id": k.name, **k.render_hints()} for k in discover().values()]})


@app.command()
def estimate(
    slug: str,
    kind: str,
    language: str = "en",
    model: str | None = None,
    focus: str = "",
    instruction: str = "",
    speech_profile: str | None = None,
    source: list[str] | None = None,
) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        body = Create.model_validate(
            {
                "kind": kind,
                "language": language,
                "parameters": Parameters(
                    model=model,
                    focus=focus,
                    instruction=instruction,
                    speech_profile=speech_profile,
                    source_ids=source,
                ).model_dump(),
            }
        )
        async with registry.connection(slug) as conn:
            return await estimate_generation(conn, body)

    run(operation)


@app.command()
def make(
    slug: str,
    kind: str,
    language: str = "en",
    model: str | None = None,
    focus: str = "",
    instruction: str = "",
    speech_profile: str | None = None,
    source: list[str] | None = None,
) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        body = Create.model_validate(
            {
                "kind": kind,
                "language": language,
                "parameters": Parameters(
                    model=model,
                    focus=focus,
                    instruction=instruction,
                    speech_profile=speech_profile,
                    source_ids=source,
                ).model_dump(),
            }
        )
        async with registry.connection(slug) as conn, transaction(conn):
            return await studio.create(conn, body, "user:cli")

    run(operation)


@app.command("list")
def listing(slug: str, cursor: str | None = None) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn:
            return await studio.listing(conn, cursor=cursor)

    run(operation)


@app.command()
def show(slug: str, artifact_id: str) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn:
            return await studio.get(conn, artifact_id)

    run(operation)


@app.command()
def export(
    slug: str,
    artifact_id: str,
    destination: Path,
    format: str = "markdown",
    overwrite: Annotated[bool, typer.Option("--overwrite", help=OVERWRITE_HELP)] = False,
) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn:
            artifact = await studio.get(conn, artifact_id)
        data, _, _ = render.export(artifact, format, slug=slug)
        await asyncio.to_thread(write_notebook_file, destination, data, overwrite=overwrite)
        return {"path": str(destination), "bytes": len(data)}

    run(operation)


@app.command("schedules")
def schedule_list(slug: str) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn:
            return await studio.schedule_list(conn)

    run(operation)


@app.command("schedule-pause")
def schedule_pause(slug: str, schedule_name: str) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn, transaction(conn):
            return await studio.schedule_set_enabled(conn, schedule_name, False)

    run(operation)


@app.command("schedule-resume")
def schedule_resume(slug: str, schedule_name: str) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn, transaction(conn):
            return await studio.schedule_set_enabled(conn, schedule_name, True)

    run(operation)


@app.command("schedule-delete")
def schedule_delete(slug: str, schedule_name: str) -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        async with registry.connection(slug) as conn, transaction(conn):
            await studio.schedule_delete(conn, schedule_name)
        return {"deleted": schedule_name}

    run(operation)


@app.command("speech-check")
def speech_check(profile_name: str, language: str = "en") -> None:
    async def operation(registry: DatabaseRegistry) -> dict:
        return await speech.check_profile(
            profile_name,
            language=language,
            spool_dir=registry.settings.spool_dir.expanduser(),
        )

    run(operation)
