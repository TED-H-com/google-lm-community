import asyncio
from typing import Annotated

import typer

from glm.ops.doctor import Doctor, render

app = typer.Typer(invoke_without_command=True)


@app.callback()
def doctor(
    json_: Annotated[bool, typer.Option("--json")] = False,
    notebook: str | None = None,
    models: bool = False,
    language: Annotated[str, typer.Option("--language")] = "en",
) -> None:
    """Inspect this installation without changing notebook data."""
    if language not in {"en", "zh-Hant"}:
        raise typer.BadParameter("Use en or zh-Hant")
    report = asyncio.run(Doctor().run(notebook, models))
    typer.echo(report.model_dump_json(indent=2) if json_ else render(report, language))
    raise typer.Exit(0 if report.ok else 1)
