from typing import Any

import typer

from glm.cli.common import run as execute
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.learn import cli
from glm.learn.settings import RunInput, WatchInput
from glm.store import learn

app = typer.Typer(help="Watch pages, feeds, queries, sitemaps and existing URL sources.")


@app.command()
def add(
    slug: str,
    kind: str,
    target: str = "",
    title: str = "",
    auto_accept: bool = False,
    threshold: float = 0.84,
    daily_cap: int = 5,
    interval_hours: int = 24,
    url_prefix: str | None = None,
) -> None:
    value = WatchInput.model_validate(
        {
            "kind": kind,
            "target": target,
            "title": title,
            "auto_accept": auto_accept,
            "relevance_threshold": threshold,
            "daily_cap": daily_cap,
            "interval_hours": interval_hours,
            "url_prefix": url_prefix,
        }
    )

    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            return await learn.add_watch(conn, value)

    execute(operation)


@app.command("list")
def listing(slug: str) -> None:
    cli.listing(slug, "watches")


@app.command()
def rm(slug: str, watch_id: str) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            await learn.remove_watch(conn, watch_id)
        return {"deleted": watch_id}

    execute(operation)


@app.command()
def run(slug: str, watch_id: str | None = None) -> None:
    cli.enqueue(slug, RunInput(watch_id=watch_id))
