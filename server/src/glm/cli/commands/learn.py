from typing import Annotated, Any

import typer

from glm.cli.common import run as execute
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.learn import cli
from glm.learn.settings import Policy, RunInput
from glm.store import learn

app = typer.Typer(help="Run and configure daily notebook learning.")


@app.command()
def run(
    slug: str,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    force_digest: Annotated[bool, typer.Option("--force-digest")] = False,
    embedding_set: Annotated[str | None, typer.Option()] = None,
) -> None:
    cli.enqueue(
        slug, RunInput(dry_run=dry_run, force_digest=force_digest, embedding_set_id=embedding_set)
    )


@app.command()
def status(slug: str) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn:
            return {
                "settings": (await learn.policy(conn)).model_dump(),
                "usage": await learn.usage(conn),
                "runs": await learn.listing(conn, "runs", limit=10),
            }

    execute(operation)


@app.command()
def configure(slug: str, settings_json: str) -> None:
    """Merge a JSON object into notebook learning policy and update its schedule."""
    import json

    patch = json.loads(settings_json)

    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            value = await learn.policy(conn)
            return await learn.configure(
                conn, Policy.model_validate({**value.model_dump(), **patch})
            )

    execute(operation)
