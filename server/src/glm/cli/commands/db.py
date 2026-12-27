"""Database management commands."""

import os
from typing import Annotated

import typer

from glm.archive.errors import RestoreRunning
from glm.cli.common import SESSION_LIMIT_MESSAGE, run
from glm.db import lifecycle, migrations
from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, session_limit
from glm.dto import Diagnosis, StorageStats
from glm.jobs.registry import discover
from glm.store import archive_fence, stats

app = typer.Typer(help="Bootstrap, initialize and inspect notebook databases.")


async def _require_readable(conn: Connection) -> None:
    if not await archive_fence.readable(conn):
        raise RestoreRunning(
            "This notebook has an incomplete restore; finish it before inspecting it"
        )


@app.command()
def bootstrap(
    slug: str,
    admin_user: Annotated[str, typer.Option()],
    admin_password_env: Annotated[str, typer.Option()],
) -> None:
    async def operation(reg: DatabaseRegistry) -> dict[str, str | bool]:
        config = (await reg.entries())[slug]
        await lifecycle.bootstrap(config, admin_user, os.environ[admin_password_env])
        return {"slug": slug, "bootstrapped": True}

    run(operation)


@app.command()
def init(
    slug: str,
    title: Annotated[str, typer.Option()],
    embedding: Annotated[str, typer.Option()] = "oracle_onnx",
) -> None:
    run(lambda reg: lifecycle.initialize(reg, slug, title, embedding))


@app.command("list")
def list_databases() -> None:
    async def operation(reg: DatabaseRegistry):
        items = await reg.list()
        if any(session_limit(item.error) for item in items):
            raise RuntimeError(SESSION_LIMIT_MESSAGE)
        return items

    run(operation)


@app.command()
def migrate(
    slug: Annotated[str | None, typer.Argument()] = None,
    all_: Annotated[bool, typer.Option("--all")] = False,
) -> None:
    if bool(slug) == all_:
        raise typer.BadParameter("Specify one slug or --all")
    if not all_:

        async def operation(reg: DatabaseRegistry) -> dict[str, list[int]]:
            assert slug is not None
            async with reg.connection(slug) as conn:
                return {slug: await migrations.migrate(conn)}

        run(operation)
        return

    async def migrate_all() -> int:

        reg = DatabaseRegistry()
        failed = False
        capacity_failed = False
        try:
            entries = await reg.entries()
            for name in entries:
                try:
                    cm = reg.connection(name)
                    conn = await cm.__aenter__()
                except Exception as exc:
                    if session_limit(exc):
                        capacity_failed = True
                        failed = True
                        continue
                    reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                    typer.echo(f"{name}: unreachable: {reason}")
                    continue
                try:
                    applied = await migrations.migrate(conn)
                except Exception as exc:
                    if session_limit(exc):
                        capacity_failed = True
                    else:
                        reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                        typer.echo(f"{name}: failed: {reason}")
                    failed = True
                    await cm.__aexit__(type(exc), exc, exc.__traceback__)
                else:
                    await cm.__aexit__(None, None, None)
                    if applied:
                        versions = ",".join(f"{v:03d}" for v in applied)
                        typer.echo(f"{name}: migrated {versions}")
                    else:
                        typer.echo(f"{name}: up to date")
        finally:
            await reg.close()
        if capacity_failed:
            typer.echo(f"Error: {SESSION_LIMIT_MESSAGE}", err=True)
        return 1 if failed else 0

    import asyncio

    try:
        code = asyncio.run(migrate_all())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(2) from exc
    if code:
        raise typer.Exit(code)


@app.command()
def check(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> Diagnosis:
        async with reg.connection(slug) as conn:
            await _require_readable(conn)
            return await lifecycle.check(conn, handler_kinds=discover().keys())

    run(operation)


@app.command("stats")
def storage(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> StorageStats:
        entry = (await reg.entries())[slug]
        async with reg.connection(slug) as conn:
            await _require_readable(conn)
            return await stats.get(conn, entry.quota_gb)

    run(operation)


@app.command()
def reembed(slug: str, embedding: Annotated[str, typer.Option()] = "oracle_onnx") -> None:
    """Queue a resumable embedding-set rebuild; the old set remains searchable."""
    from glm.db.sql import transaction
    from glm.store import jobs

    if embedding not in {"fake", "oracle_onnx"}:
        raise typer.BadParameter("embedding must be oracle_onnx or fake")

    async def operation(reg: DatabaseRegistry) -> object:
        async with reg.connection(slug) as conn, transaction(conn):
            return await jobs.enqueue(
                conn,
                "notebook.reembed",
                {"embedding": embedding},
                dedupe_key="notebook.reembed",
                created_by="user:cli",
            )

    run(operation)
