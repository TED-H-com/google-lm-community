from typing import Any

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.learn import cli
from glm.store import learn

app = typer.Typer(help="Inspect, dismiss or reopen unanswered questions.")


@app.command("list")
def listing(slug: str, state: str | None = None) -> None:
    cli.listing(slug, "gaps", state)


@app.command()
def dismiss(slug: str, gap_id: str, reopen: bool = False) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            await learn.lock(conn)
            return await learn.gap_state(conn, gap_id, "open" if reopen else "dismissed")

    run(operation)
