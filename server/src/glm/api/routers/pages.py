"""Page-only endpoints; generation remains on ask/messages with format=page|auto."""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import Field

from glm.answer.types import Message
from glm.api.deps import DB, ReadActor, WriteActor, ready, registry
from glm.api.errors import APIError
from glm.db.sql import transaction
from glm.dto import RequestBody
from glm.pages.renderer import VERSION, Renderer, RendererUnavailable
from glm.store import chat, pages

router = APIRouter()


class Preview(RequestBody):
    draft: str = Field(max_length=65536)
    message_id: str | None = None
    lang: Literal["en", "zh-TW"] = "en"
    theme: Literal["workspace", "paper"] = "workspace"
    mode: Literal["light", "dark"] = "light"
    template: Literal["doc", "sheet"] = "doc"


class Feedback(RequestBody):
    block_key: str = Field(min_length=1, max_length=200)
    kind: Literal["useful", "wrong", "followup"]
    note: str | None = Field(default=None, max_length=4000)


def renderer(request: Request) -> Renderer:
    if not hasattr(request.app.state, "page_renderer"):
        request.app.state.page_renderer = Renderer()
    return request.app.state.page_renderer


async def read_message(request: Request, nb: str, message_id: str) -> Message:
    await ready(request, nb)
    async with registry(request).connection(nb) as conn:
        m = await chat.get_message(conn, message_id)
        if m.format != "page" or not m.page:
            raise APIError(409, "not_page", "This message is not a page.")
        if m.page.get("renderer_version") != VERSION:
            raise APIError(
                409, "renderer_version", "This page needs its original renderer version."
            )
        await pages.hydrate_aliases(conn, m)
    return m


async def render_message(request: Request, m: Message, **options):
    assert m.page
    try:
        result = await renderer(request).render(
            m.content,
            m.page["aliases"],
            lang=m.page["lang"],
            template=m.page.get("template", "sheet"),
            evidence=m.evidence,
            gap=m.gap,
            gap_code=m.gap_code,
            **options,
        )
    except RendererUnavailable as exc:
        logging.getLogger(__name__).warning("Page renderer unavailable", exc_info=exc)
        raise APIError(
            503, "page_unavailable", "Page rendering is unavailable / 頁面轉譯無法使用"
        ) from exc
    if not result["ok"]:
        raise APIError(422, "page_invalid", "Stored draft could not be rendered.")
    return result


@router.get("/notebooks/{nb}/pages/status")
async def status(request: Request, nb: str, actor: ReadActor):
    await ready(request, nb)
    reason = await renderer(request).check()
    return {
        "available": reason is None,
        "reason": reason,
        "renderer_version": VERSION,
        "png_available": False,
        "png_reason": "Headless image export is not installed.",
    }


def _page_title(content: str | None) -> str:
    for line in (content or "").splitlines():
        cleaned = line.lstrip("# ").strip()
        if cleaned:
            return cleaned[:200]
    return "Untitled"


@router.get("/notebooks/{nb}/pages")
async def listing(
    conn: DB,
    actor: ReadActor,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
):
    records = await pages.list_pages(conn, limit, cursor)
    return {
        "items": [
            {
                "id": r["id"],
                "thread_id": r["thread_id"],
                "title": _page_title(r["content"]),
                "created_at": r["created_at"],
            }
            for r in records[:limit]
        ],
        "next_cursor": records[limit - 1]["id"] if len(records) > limit else None,
    }


@router.get("/notebooks/{nb}/messages/{message_id}/page-data", response_model=Message)
async def page_data(request: Request, nb: str, message_id: str, actor: ReadActor):
    return await read_message(request, nb, message_id)


@router.get("/notebooks/{nb}/messages/{message_id}/page")
async def download(
    request: Request,
    nb: str,
    message_id: str,
    actor: ReadActor,
    mode: Literal["light", "dark"] = "light",
    theme: Literal["workspace", "paper"] = "workspace",
):
    m = await read_message(request, nb, message_id)
    result = await render_message(request, m, mode=mode, theme=theme)
    return Response(
        result["html"],
        media_type="text/html",
        headers={
            "Content-Security-Policy": result["csp"]
            + "; sandbox allow-scripts; frame-ancestors 'none'",
            "Content-Disposition": f'attachment; filename="page-{m.id}.html"',
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )


@router.get("/notebooks/{nb}/messages/{message_id}/page.png")
async def png(request: Request, nb: str, message_id: str, actor: ReadActor):
    await read_message(request, nb, message_id)
    raise APIError(503, "page_png_unavailable", "Headless image export is not installed.")


@router.post("/notebooks/{nb}/pages/render")
async def preview(request: Request, nb: str, body: Preview, actor: WriteActor):
    await ready(request, nb)
    aliases = {}
    if body.message_id:
        m = await read_message(request, nb, body.message_id)
        aliases = m.page["aliases"] if m.page else {}
    try:
        return await renderer(request).render(
            body.draft,
            aliases,
            lang=body.lang,
            theme=body.theme,
            mode=body.mode,
            template=body.template,
        )
    except RendererUnavailable as exc:
        logging.getLogger(__name__).warning("Page renderer unavailable", exc_info=exc)
        raise APIError(
            503, "page_unavailable", "Page rendering is unavailable / 頁面轉譯無法使用"
        ) from exc


@router.post("/notebooks/{nb}/messages/{message_id}/page-feedback", status_code=201)
async def feedback(request: Request, nb: str, message_id: str, body: Feedback, actor: WriteActor):
    m = await read_message(request, nb, message_id)
    assert m.page
    block = next((b for b in m.page["blocks"] if b["key"] == body.block_key), None)
    if not block:
        raise APIError(422, "page_block_unknown", "The block is not part of this message.")
    async with registry(request).connection(nb) as conn, transaction(conn):
        value = await pages.feedback(conn, m.id, body.block_key, body.kind, body.note, actor)
    return {"id": value, "block_key": body.block_key, "kind": body.kind}


class PageQuestion(RequestBody):
    question: str = Field(min_length=1, max_length=16000)
    thread_id: str | None = None
    model: str | None = None
    format: Literal["markdown", "page", "auto"] = "page"
    stream: bool = True


@router.post("/notebooks/{nb}/pages/answers")
async def question(request: Request, nb: str, body: PageQuestion, actor: WriteActor):
    from glm.answer.types import MessageRequest
    from glm.api.routers.answers import send

    await ready(request, nb)
    thread_id = body.thread_id
    if thread_id is None:
        async with registry(request).connection(nb) as conn, transaction(conn):
            thread_id = (await chat.create_thread(conn)).id
    return await send(
        request,
        nb,
        thread_id,
        MessageRequest(
            content=body.question,
            model=body.model,
            format=body.format,
            stream=body.stream,
        ),
        actor,
    )
