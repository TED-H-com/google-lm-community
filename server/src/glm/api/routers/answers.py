from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, FastAPI, Query, Request, Response
from fastapi.responses import StreamingResponse

from glm.answer.service import Answers
from glm.answer.types import (
    AskRequest,
    AskResult,
    Exchange,
    Message,
    MessageRequest,
    NoteResult,
    Thread,
    ThreadCreate,
    ThreadPatch,
)
from glm.api.deps import DB, Owner, ReadActor, WriteActor, ready, registry
from glm.api.errors import APIError
from glm.api.sse import stream
from glm.db.sql import transaction
from glm.dto import Page
from glm.llm.profiles import ModelList
from glm.retrieve.types import SearchRequest, SearchResult
from glm.store import chat


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if not hasattr(app.state, "answers"):
        app.state.answers = Answers(app.state.registry)
    await app.state.answers.recover()
    yield


router = APIRouter(lifespan=lifespan)
Limit = Annotated[int, Query(ge=1, le=200)]


def service(request: Request) -> Answers:
    if not hasattr(request.app.state, "answers"):
        request.app.state.answers = Answers(registry(request))
    return request.app.state.answers


@router.get("/models", response_model=ModelList)
async def models(request: Request, actor: Owner) -> ModelList:
    return await service(request).profiles.listing()


@router.get("/notebooks/{nb}/models", response_model=ModelList)
async def notebook_models(request: Request, nb: str, actor: ReadActor) -> ModelList:
    """The model profiles a session of this notebook can ask with.

    Anyone who may read the notebook may see the names; why a profile is unavailable says
    things about the machine (a missing program, an unset variable) and stays with the owner."""
    listing = await service(request).profiles.listing()
    if actor.startswith("user:"):
        return listing
    return listing.model_copy(
        update={"items": [item.model_copy(update={"reason": None}) for item in listing.items]}
    )


@router.post("/notebooks/{nb}/search", response_model=SearchResult)
async def find(request: Request, nb: str, body: SearchRequest, actor: ReadActor) -> SearchResult:
    await ready(request, nb)
    return await service(request).search(nb, body)


@router.get("/notebooks/{nb}/threads", response_model=Page[Thread])
async def threads(
    conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> Page[Thread]:
    return await chat.list_threads(conn, limit, cursor)


@router.post("/notebooks/{nb}/threads", response_model=Thread, status_code=201)
async def create_thread(body: ThreadCreate, conn: DB, actor: WriteActor) -> Thread:
    return await chat.create_thread(conn, body.title)


@router.get("/notebooks/{nb}/threads/{thread_id}", response_model=Thread)
async def get_thread(thread_id: str, conn: DB, actor: ReadActor) -> Thread:
    return await chat.get_thread(conn, thread_id)


@router.patch("/notebooks/{nb}/threads/{thread_id}", response_model=Thread)
async def rename(thread_id: str, body: ThreadPatch, conn: DB, actor: WriteActor) -> Thread:
    return await chat.rename_thread(conn, thread_id, body.title)


@router.delete("/notebooks/{nb}/threads/{thread_id}", status_code=204)
async def delete(thread_id: str, conn: DB, actor: WriteActor) -> Response:
    await chat.delete_thread(conn, thread_id)
    return Response(status_code=204)


@router.get("/notebooks/{nb}/threads/{thread_id}/messages", response_model=Page[Message])
async def messages(
    thread_id: str, conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> Page[Message]:
    return await chat.list_messages(conn, thread_id, limit, cursor)


@router.post(
    "/notebooks/{nb}/threads/{thread_id}/messages",
    response_model=Exchange,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def send(
    request: Request, nb: str, thread_id: str, body: MessageRequest, actor: WriteActor
) -> Exchange | StreamingResponse:
    await ready(request, nb)
    answers = service(request)
    if body.format != "markdown":
        from glm.api.routers.pages import renderer
        from glm.pages.service import PageAnswers

        if not hasattr(request.app.state, "page_answers"):
            request.app.state.page_answers = PageAnswers(answers, renderer(request))
        answers = request.app.state.page_answers
    prepared = await answers.prepare(nb, thread_id, body)
    if body.stream:
        return stream(request, answers.events(prepared))
    result = await answers.answer(prepared)
    if result.assistant_message.error:
        status = (
            503
            if result.assistant_message.error["code"] == "notebook_configuration_unavailable"
            else 502
        )
        raise APIError(status, **result.assistant_message.error)
    return result


@router.post("/notebooks/{nb}/ask", response_model=AskResult)
async def ask(request: Request, nb: str, body: AskRequest, actor: WriteActor) -> AskResult:
    await ready(request, nb)
    thread_id = body.thread_id
    if thread_id is None:
        async with registry(request).connection(nb) as conn, transaction(conn):
            thread_id = (await chat.create_thread(conn)).id
    result = await send(
        request,
        nb,
        thread_id,
        MessageRequest(
            content=body.question,
            model=body.model,
            source_ids=body.source_ids,
            context_mode=body.context_mode,
            format=body.format,
            stream=False,
        ),
        actor,
    )
    assert isinstance(result, Exchange)
    return AskResult(thread_id=thread_id, message=result.assistant_message)


@router.post(
    "/notebooks/{nb}/messages/{message_id}/note", status_code=202, response_model=NoteResult
)
async def note(request: Request, nb: str, message_id: str, actor: WriteActor) -> NoteResult:
    await ready(request, nb)
    return await service(request).save_note(nb, message_id, actor)
