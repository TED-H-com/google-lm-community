"""Stateless ask for read grants. Only owners can access stored research."""

import asyncio
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from glm.answer.service import Prepared
from glm.answer.types import Message, ThreadPatch
from glm.api.deps import DB, Credentials, notebook_transaction, owner, owner_actor, ready
from glm.api.errors import APIError
from glm.api.routers.answers import Limit, service
from glm.api.sse import stream
from glm.api.usage import record_usage
from glm.asyncio_tools import cancel_tasks
from glm.auth import grants
from glm.dto import Page
from glm.llm.base import Turn
from glm.research import service as research
from glm.research.types import CreateResearch, ResearchSend, ResearchThread, StatelessAsk
from glm.retrieve import federated
from glm.store import research as store


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(tags=["research"], dependencies=[Depends(private)])
# Check Owner even before the notebook dependency opens a session.
threads = APIRouter(prefix="/notebooks/{nb}/research/threads", dependencies=[Depends(owner)])
STREAM: dict[int | str, dict[str, Any]] = {200: {"content": {"text/event-stream": {}}}}


async def _send(request: Request, prepared: Prepared) -> Message | StreamingResponse:
    answers = service(request)
    if prepared.request.stream:
        response = stream(request, research.events(answers, prepared))
        private(response)
        return response
    # A non-streaming client may also close the connection during generation.
    task = asyncio.create_task(research.answer(answers, prepared))
    try:
        while not task.done():
            await asyncio.wait([task], timeout=0.25)
            if not task.done() and await request.is_disconnected():
                raise APIError(499, "cancelled", "Client disconnected")
        return task.result()
    finally:
        await cancel_tasks([task])


async def access(request: Request, credentials: Credentials) -> grants.GrantSurvey:
    request.state.search_deadline = time.monotonic() + federated.REQUEST_BUDGET_SECONDS
    if owner_actor(request, credentials):
        return grants.GrantSurvey(privileged=True)
    return await federated.verify_search_bearer(request)


@router.post("/ask", response_model=Message, responses=STREAM)
async def ask_notebooks(
    request: Request,
    body: StatelessAsk,
    survey: Annotated[grants.GrantSurvey, Depends(access)],
) -> Message | StreamingResponse:
    def used(slug: str) -> None:
        if grant := survey.grants.get(slug):
            if grant.token:
                record_usage(request, slug, grant.token)

    readable: dict[str, str | None] | None = (
        None
        if survey.privileged
        else {s: g.token.id for s, g in survey.grants.items() if g.token and "read" in g.scopes}
    )
    prepared = await research.prepare(
        service(request),
        ResearchSend(
            content=body.question, model=body.model, stream=body.stream, selection=body.selection()
        ),
        readable=readable,
        history=[Turn(**t.model_dump()) for t in body.history],
        deadline=request.state.search_deadline,
        unchecked=survey.unchecked,
        on_search=used,
    )
    return await _send(request, prepared)


@threads.get("")
async def list_research(
    conn: DB, limit: Limit = 50, cursor: str | None = None
) -> Page[ResearchThread]:
    return await store.listing(conn, limit, cursor)


@threads.post("", status_code=201)
async def create_research(request: Request, nb: str, body: CreateResearch) -> ResearchThread:
    async with notebook_transaction(request, nb) as conn:
        return await store.create(conn, body)


@threads.get("/{thread_id}")
async def get_research(conn: DB, thread_id: str) -> ResearchThread:
    return await store.get(conn, thread_id)


@threads.patch("/{thread_id}")
async def rename_research(
    request: Request, nb: str, thread_id: str, body: ThreadPatch
) -> ResearchThread:
    async with notebook_transaction(request, nb) as conn:
        return await store.rename(conn, thread_id, body.title)


@threads.delete("/{thread_id}", status_code=204)
async def delete_research(request: Request, nb: str, thread_id: str) -> Response:
    async with notebook_transaction(request, nb) as conn:
        await store.delete(conn, thread_id)
    return Response(status_code=204)


@threads.get("/{thread_id}/messages")
async def research_messages(
    conn: DB, thread_id: str, limit: Limit = 50, cursor: str | None = None
) -> Page[Message]:
    return await store.messages(conn, thread_id, limit, cursor)


@threads.post("/{thread_id}/messages", response_model=Message, responses=STREAM)
async def send_research(
    request: Request, nb: str, thread_id: str, body: ResearchSend
) -> Message | StreamingResponse:
    await ready(request, nb)
    prepared = await research.prepare(service(request), body, storage=nb, thread_id=thread_id)
    return await _send(request, prepared)


@threads.delete("/{thread_id}/messages/{message_id}", status_code=204)
async def delete_research_message(
    request: Request, nb: str, thread_id: str, message_id: str
) -> Response:
    async with notebook_transaction(request, nb) as conn:
        await store.delete(conn, thread_id, message_id)
    return Response(status_code=204)


@threads.get("/{thread_id}/export", responses={200: {"content": {"text/markdown": {}}}})
async def export_research(conn: DB, thread_id: str) -> Response:
    thread = await store.get(conn, thread_id)
    lines = ["# " + thread.title, ""]
    cursor = None
    while True:
        page = await store.messages(conn, thread.id, 100, cursor)
        for m in page.items:
            if m.role == "user":
                lines.extend(["## Question / 提問", "", m.content, ""])
                continue
            lines.extend([f"## Answer / 回答 · Derived / 衍生 ({m.status})", "", m.content, ""])
            if m.coverage and m.coverage.partial:
                lines.extend(["**Incomplete coverage / 僅搜尋部分筆記本**", ""])
            for c in m.citations:
                lines.extend(
                    [
                        f"[{c.marker}] {c.notebook} ({c.notebook_id}) · "
                        f"{c.source_title or c.source_id}",
                        f"{c.source_id} v{c.version} [{c.char_start}, {c.char_end}) "
                        f"· {c.provenance}",
                        "",
                        "> " + c.quote.replace("\n", "\n> "),
                        "",
                    ]
                )
        cursor = page.next_cursor
        if not cursor:
            break
    return Response(
        "\n".join(lines),
        media_type="text/markdown",
        headers={
            "Content-Disposition": f'attachment; filename="research-{thread.id}.md"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


router.include_router(threads)
