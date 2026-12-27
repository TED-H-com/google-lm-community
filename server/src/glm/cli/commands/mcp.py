"""Local stdio transport: stdout belongs exclusively to the MCP protocol."""

import asyncio
from typing import Annotated

import typer
from mcp.server.stdio import stdio_server

from glm.answer.service import Answers
from glm.cli.common import SESSION_LIMIT_MESSAGE
from glm.db.registry import DatabaseRegistry
from glm.db.sql import session_limit
from glm.mcp.auth import LOCAL, Access
from glm.mcp.server import create_server
from glm.mcp.tools import Tools

name = ""
app = typer.Typer()


@app.command()
def mcp(
    notebook: Annotated[str | None, typer.Option("--notebook")] = None,
    read_only: Annotated[bool, typer.Option("--read-only")] = False,
) -> None:
    """Expose local notebooks over stdio. GLM_MCP_FILE_ROOT opts into local file import."""

    async def run() -> None:
        registry = DatabaseRegistry()
        try:
            entries = await registry.entries()
            if notebook and notebook not in entries:
                raise ValueError("Unknown notebook")
            slugs = [notebook] if notebook else list(entries)
            access = Access(
                LOCAL.actor, LOCAL.name, frozenset({"read"}) if read_only else LOCAL.scopes
            )
            server = create_server(
                Tools(Answers(registry), {s: access for s in slugs}, stdio=True), notebook
            )
            async with stdio_server() as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
        finally:
            await registry.close()

    try:
        asyncio.run(run())
    except Exception as exc:
        if not session_limit(exc):
            raise
        typer.echo(f"Error: {SESSION_LIMIT_MESSAGE}", err=True)
        raise typer.Exit(1) from exc
