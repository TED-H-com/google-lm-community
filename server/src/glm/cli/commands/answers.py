"""Root ask/search commands, discovered as an unnamed Typer group."""

import asyncio
from contextlib import aclosing
from pathlib import Path
from typing import Annotated, Literal

import typer

from glm.answer.service import Answers
from glm.answer.types import Message, MessageRequest
from glm.cli.common import output, run
from glm.cli.notebook_file import OVERWRITE_HELP, write_notebook_file
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.openai_compat.service import CitationStream
from glm.retrieve import search as retrieve
from glm.retrieve.types import SearchRequest
from glm.store import chat

name = ""
app = typer.Typer()


@app.command()
def ask(
    slug: str,
    question: str,
    model: str | None = None,
    thread: str | None = None,
    format: Literal["markdown", "page", "auto"] = "markdown",
    out: Path | None = None,
    overwrite: Annotated[bool, typer.Option("--overwrite", help=OVERWRITE_HELP)] = False,
    json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Ask a question. Exits with status 141 if the stdout pipe closes early."""

    async def operation(registry: DatabaseRegistry) -> None:
        thread_id = thread
        if thread_id is None:
            async with registry.connection(slug) as conn, transaction(conn):
                thread_id = (await chat.create_thread(conn)).id
        answers = Answers(registry)
        if format != "markdown":
            from glm.pages.service import PageAnswers

            answers = PageAnswers(answers)
        prepared = await answers.prepare(
            slug, thread_id, MessageRequest(content=question, model=model, format=format)
        )
        text: CitationStream | None = None
        async with aclosing(answers.events(prepared)) as events:
            async for event in events:
                # The start event resolves auto. Page drafts can be reset or
                # rewritten as Markdown, so only stream cited Markdown deltas.
                if event.name == "message.started" and not json:
                    if event.data["assistant_message"]["format"] == "markdown":
                        text = CitationStream()
                if event.name == "delta" and text is not None:
                    if visible := text.feed(event.data["text"]):
                        typer.echo(visible, nl=False)
                if event.name not in {"message.completed", "error"}:
                    continue
                message = Message.model_validate(event.data["message"])
                if json:
                    async with registry.connection(slug) as conn:
                        trace = await chat.get_trace(conn, message.id)
                    output(
                        {
                            "thread_id": thread_id,
                            "message": message.model_dump(mode="json"),
                            "planning": trace.get("planning"),
                            "timing_ms": trace.get("stages_ms"),
                        }
                    )
                else:
                    remaining = text.rest(message.content) if text is not None else message.content
                    typer.echo(remaining + "\n")
                    for citation in message.citations:
                        typer.echo(
                            f"[{citation.marker}] {citation.source_title or citation.source_id} "
                            f"(v{citation.version}, {citation.char_start}:{citation.char_end})"
                        )
                    typer.echo(f"Thread: {thread_id}; evidence: {message.evidence}")
                if out and not message.error:
                    if message.format == "page" and message.page:
                        from glm.pages.renderer import Renderer

                        rendered = await Renderer().render(
                            message.content,
                            message.page["aliases"],
                            lang=message.page["lang"],
                            evidence=message.evidence,
                            gap=message.gap,
                        )
                        if not rendered["ok"]:
                            raise RuntimeError("Page export failed")
                        await asyncio.to_thread(
                            write_notebook_file, out, rendered["html"], overwrite=overwrite
                        )
                    else:
                        await asyncio.to_thread(
                            write_notebook_file, out, message.content, overwrite=overwrite
                        )
                if message.error:
                    raise RuntimeError(message.error["detail"])

    run(operation)


@app.command()
def search(
    slug: str,
    query: str,
    mode: str = "hybrid",
    k: Annotated[int, typer.Option("-k", min=1, max=100)] = 10,
) -> None:
    async def operation(registry: DatabaseRegistry):
        request = SearchRequest.model_validate({"query": query, "mode": mode, "k": k})
        return await retrieve(registry, slug, request)

    run(operation)
