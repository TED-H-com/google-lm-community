"""Research from the local operator CLI. Persistence is explicit."""

from dataclasses import replace
from typing import Annotated

import typer

from glm.answer.service import Answers
from glm.cli.common import output, run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import Page
from glm.mcp.render import ask_notebooks
from glm.research import service
from glm.research.types import CreateResearch, ResearchSend, ResearchThread, Selection
from glm.store import research

app = typer.Typer(help="Ask across notebooks or continue a saved research conversation.")


@app.command()
def ask(
    question: str,
    notebook: Annotated[
        list[str] | None,
        typer.Option("--notebook", "-n", help="Repeat for each notebook to search."),
    ] = None,
    store: Annotated[
        str | None, typer.Option(help="Save in this notebook. Omit for a stateless answer.")
    ] = None,
    thread: Annotated[str | None, typer.Option(help="Continue this thread in --store.")] = None,
    model: str | None = None,
    json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    if thread and not store:
        raise typer.BadParameter("--thread requires --store")

    async def operation(registry: DatabaseRegistry) -> None:
        selection = Selection(notebooks=notebook) if notebook else None
        body = ResearchSend(content=question, model=model, selection=selection)
        answers = Answers(registry)
        # Validate scope and model before committing a new owner conversation.
        prepared = await service.prepare(
            answers, body, storage=store if thread and store else "", thread_id=thread or ""
        )
        if store and not thread:
            async with registry.connection(store) as conn, transaction(conn):
                created = await research.create(
                    conn, CreateResearch(title=question[:80], selection=selection or Selection())
                )
            prepared = replace(prepared, slug=store, thread_id=created.id)
        message = await service.answer(answers, prepared)
        value = message.model_dump(mode="json")
        if json:
            output(value)
        else:
            typer.echo(ask_notebooks(value))

    run(operation)


@app.command("list")
def listing(store: str, cursor: str | None = None) -> None:
    async def operation(registry: DatabaseRegistry) -> Page[ResearchThread]:
        async with registry.connection(store) as conn:
            return await research.listing(conn, 50, cursor)

    run(operation)
