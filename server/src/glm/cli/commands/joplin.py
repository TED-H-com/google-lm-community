from pathlib import Path
from typing import Annotated

import typer

from glm.cli.common import run
from glm.cli.notebook_file import OVERWRITE_HELP, open_notebook_file
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.joplin import management
from glm.joplin.archive import export_archive, import_archive
from glm.joplin.settings import JoplinSettings
from glm.store import joplin as store

app = typer.Typer(help="Sync, import and export notes with Joplin.")


def base(reg: DatabaseRegistry) -> str:
    return JoplinSettings().public_url or f"http://{reg.settings.host}:{reg.settings.port}"


@app.command()
def status(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        async with reg.connection(slug) as conn:
            return await management.status(conn, slug, base(reg))

    run(operation)


@app.command()
def enable(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        async with reg.connection(slug) as conn, transaction(conn):
            return await management.enable(conn, slug, base(reg))

    run(operation)


@app.command()
def disable(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        async with reg.connection(slug) as conn, transaction(conn):
            return await management.disable(conn)

    run(operation)


@app.command()
def reproject(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        async with reg.connection(slug) as conn, transaction(conn):
            await store.state(conn, lock=True)
            await store.mark_all(conn)
        return {"queued": True}

    run(operation)


@app.command("import")
def import_notes(
    slug: str,
    path: Path,
    folder: Annotated[list[str] | None, typer.Option()] = None,
    dry_run: bool = False,
) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        return await import_archive(reg, slug, path, folders=folder, dry_run=dry_run)

    run(operation)


@app.command("export")
def export_notes(
    slug: str,
    path: Path,
    overwrite: Annotated[bool, typer.Option("--overwrite", help=OVERWRITE_HELP)] = False,
) -> None:
    async def operation(reg: DatabaseRegistry) -> JsonObject:
        with open_notebook_file(path, overwrite=overwrite) as file:
            count = await export_archive(reg, slug, file)
        return {"notes": count, "path": str(path)}

    run(operation)
