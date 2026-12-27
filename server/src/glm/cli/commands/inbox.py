from typing import Any

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.learn import cli
from glm.store import learn

app = typer.Typer(help="Review suggested sources before adding them as evidence.")


@app.command("list")
def listing(slug: str, state: str = "new") -> None:
    cli.listing(slug, "inbox", state)


def decision(slug: str, candidate_id: str, accepted: bool) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            return await (
                learn.accept(conn, candidate_id) if accepted else learn.reject(conn, candidate_id)
            )

    run(operation)


@app.command()
def accept(slug: str, candidate_id: str) -> None:
    decision(slug, candidate_id, True)


@app.command()
def reject(slug: str, candidate_id: str) -> None:
    decision(slug, candidate_id, False)
