from typing import Annotated

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.mcp.connect import recipes
from glm.mcp.settings import MCPSettings

name = ""
app = typer.Typer()


@app.command()
def connect(
    slug: str,
    client: Annotated[str | None, typer.Option()] = None,
    language: Annotated[str, typer.Option("--language")] = "en",
) -> None:
    """Print connection recipes without embedding secrets (en or zh-Hant)."""
    if language not in {"en", "zh-Hant"}:
        raise typer.BadParameter("Use en or zh-Hant")

    async def operation(registry: DatabaseRegistry) -> None:
        if slug not in await registry.entries():
            raise ValueError("Unknown notebook")
        base = MCPSettings().public_url or f"http://127.0.0.1:{registry.settings.port}"
        help = recipes(slug, base)
        selected = [r for r in help.recipes if client is None or r.client == client]
        if not selected:
            raise ValueError("Unknown client: " + ", ".join(r.client for r in help.recipes))
        for recipe in selected:
            typer.echo(
                recipe.title[language]
                + "\n"
                + recipe.instructions[language]
                + "\n\n"
                + recipe.config
                + "\n"
            )

    run(operation)
