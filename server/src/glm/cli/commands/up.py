import asyncio
import logging

import typer

from glm.ops.supervisor import supervise

app = typer.Typer(invoke_without_command=True)


@app.callback()
def up() -> None:
    """Run the API and worker together with bounded restarts and graceful shutdown."""
    logging.basicConfig(level=logging.INFO)
    raise typer.Exit(asyncio.run(supervise()))
