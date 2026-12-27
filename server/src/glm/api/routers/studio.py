"""Studio endpoints, discovered without a shared router registry."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse

from glm.api.deps import DB, ReadActor, TokensActor, WriteActor, ready, registry
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.asyncio_tools import protected
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import session_limit
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.store import blobs, schedules, studio
from glm.studio import feed, render
from glm.studio.registry import kinds
from glm.studio.service import estimate_generation
from glm.studio.types import (
    Create,
    Regenerate,
    ScheduleBody,
    SchedulePatch,
    StudioArtifact,
    StudioEstimate,
    StudioFeedToken,
    StudioKindList,
    StudioSavedNote,
    StudioScheduleList,
    StudioScheduleView,
    StudioSourceOptionList,
    StudioSummaryList,
    StudioTemplateList,
    StudioTemplateView,
    Template,
)

router = APIRouter(prefix="/notebooks/{nb}/artifacts", tags=["studio"])
Limit = Annotated[int, Query(ge=1, le=200)]


@router.get("/kinds", response_model=StudioKindList)
async def kind_list(actor: ReadActor) -> dict:
    return {
        "items": [
            {
                "id": k.name,
                "labels": {"en": k.label("en"), "zh-Hant": k.label("zh-Hant")},
                **k.render_hints(),
            }
            for k in kinds().values()
        ],
        "next_cursor": None,
    }


@router.get("/sources", response_model=StudioSourceOptionList)
async def source_options(
    conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None
) -> dict:
    return await studio.source_options(conn, limit, cursor)


@router.get("/templates", response_model=StudioTemplateList)
async def templates(conn: DB, actor: ReadActor) -> dict:
    return await studio.template_list(conn)


@router.post("/templates", status_code=201, response_model=StudioTemplateView)
async def template_create(body: Template, conn: DB, actor: WriteActor) -> dict:
    return await studio.template_save(conn, body)


@router.delete("/templates/{template_id}", status_code=204)
async def template_delete(template_id: str, conn: DB, actor: WriteActor) -> Response:
    await studio.template_delete(conn, template_id)
    return Response(status_code=204)


@router.post("/estimate", response_model=StudioEstimate)
async def estimate(body: Create, request: Request, nb: str, actor: ReadActor) -> dict:
    await ready(request, nb)
    reg = registry(request)
    async with reg.connection(nb) as conn:
        from glm.store import notebook

        meta = await notebook.get(conn)
        stats = await studio.evidence_stats(
            conn, body.parameters, include_empty=body.kind == "extraction"
        )
    return await estimate_generation(
        None,
        body,
        notebook_settings=meta.settings if meta else {},
        stats=stats,
    )


@router.get("/schedules", response_model=StudioScheduleList)
async def schedule_list(conn: DB, actor: ReadActor) -> dict:
    return await studio.schedule_list(conn)


@router.patch("/schedules/{schedule_id}", response_model=StudioScheduleView)
async def schedule_update(
    schedule_id: str, body: SchedulePatch, conn: DB, actor: WriteActor
) -> dict:
    return await studio.schedule_set_enabled(conn, schedule_id, body.enabled)


@router.delete("/schedules/{schedule_id}", status_code=204)
async def schedule_delete(schedule_id: str, conn: DB, actor: WriteActor) -> Response:
    await studio.schedule_delete(conn, schedule_id)
    return Response(status_code=204)


@router.get("/feed-token", response_model=StudioFeedToken)
async def feed_token_get(nb: str, conn: DB, actor: TokensActor) -> dict:
    secret = await studio.feed_secret(conn, rotate=False, create_if_missing=True)
    assert secret is not None
    return {"url": feed.feed_url(nb, secret)}


@router.post("/feed-token", response_model=StudioFeedToken)
async def feed_token(nb: str, conn: DB, actor: TokensActor) -> dict:
    secret = await studio.feed_secret(conn, rotate=True)
    assert secret is not None
    return {"url": feed.feed_url(nb, secret)}


def _feed_not_found() -> APIError:
    return APIError(404, "not_found", "Not found")


async def require_feed(request: Request, nb: str, token: str) -> None:
    if not token or len(token) < 16:
        raise _feed_not_found()
    reg = registry(request)
    if nb not in await reg.entries():
        raise _feed_not_found()
    try:
        info = await reg.probe(nb)
        if info.state != "ready":
            if session_limit(info.error):
                raise DatabaseSessionLimit()
            raise _feed_not_found()
        async with reg.connection(nb) as conn:
            valid = await studio.feed_valid(conn, token)
    except (APIError, MissingNotebookConfiguration):
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from exc
        raise _feed_not_found() from None
    if not valid:
        raise _feed_not_found()


@router.get("/feed.xml")
@router.head("/feed.xml", include_in_schema=False)
async def podcast(request: Request, nb: str, token: str = "") -> Response:
    await require_feed(request, nb, token)
    async with registry(request).connection(nb) as conn:
        items = await studio.feed_items(conn)
    xml_body = feed.rss(nb, token, items)
    headers = {
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Length": str(len(xml_body)),
    }
    if request.method == "HEAD":
        return Response(b"", media_type="application/rss+xml", headers=headers)
    return Response(xml_body, media_type="application/rss+xml", headers=headers)


@router.get("/feed/{artifact_id}/audio")
@router.head("/feed/{artifact_id}/audio", include_in_schema=False)
async def podcast_audio(request: Request, nb: str, artifact_id: str, token: str = "") -> Response:
    await require_feed(request, nb, token)
    return await stream_audio(request, nb, artifact_id)


@router.post("", status_code=202, response_model=StudioArtifact)
async def create(body: Create, conn: DB, actor: WriteActor) -> dict:
    return await studio.create(conn, body, actor)


@router.get("", response_model=StudioSummaryList)
async def listing(conn: DB, actor: ReadActor, limit: Limit = 50, cursor: str | None = None) -> dict:
    return await studio.listing(conn, limit, cursor)


@router.get("/{artifact_id}", response_model=StudioArtifact)
async def detail(artifact_id: str, conn: DB, actor: ReadActor) -> dict:
    return await studio.get(conn, artifact_id)


@router.post("/{artifact_id}/cancel", response_model=StudioArtifact)
async def cancel(artifact_id: str, conn: DB, actor: WriteActor) -> dict:
    return await studio.cancel(conn, artifact_id)


@router.post("/{artifact_id}/resume", status_code=202, response_model=StudioArtifact)
async def resume(artifact_id: str, conn: DB, actor: WriteActor) -> dict:
    return await studio.resume(conn, artifact_id, actor)


@router.post("/{artifact_id}/regenerate", status_code=202, response_model=StudioArtifact)
async def regenerate(
    artifact_id: str,
    conn: DB,
    actor: WriteActor,
    body: Regenerate | None = None,
) -> dict:
    return await studio.regenerate(conn, artifact_id, body, actor)


@router.delete("/{artifact_id}", status_code=204)
async def delete(
    artifact_id: str,
    conn: DB,
    actor: WriteActor,
    delete_schedule: bool = False,
) -> Response:
    await studio.delete(conn, artifact_id, delete_schedule=delete_schedule)
    return Response(status_code=204)


@router.get("/{artifact_id}/events")
async def events(
    artifact_id: str, request: Request, nb: str, actor: ReadActor
) -> StreamingResponse:
    await ready(request, nb)
    reg = registry(request)
    async with reg.connection(nb) as conn:
        await studio.get(conn, artifact_id, steps=False)

    async def stream() -> AsyncIterator[str]:
        previous = request.headers.get("last-event-id", "")
        while not await request.is_disconnected():
            async with reg.connection(nb) as conn:
                artifact = await studio.get(conn, artifact_id, steps=False)
            data = json.dumps(
                {
                    "id": artifact_id,
                    "state": artifact["state"],
                    "progress": artifact["progress"],
                    "error": artifact["last_error"],
                },
                ensure_ascii=False,
            )
            event_id = hashlib.sha256(data.encode()).hexdigest()[:16]
            if event_id != previous:
                yield f"id: {event_id}\nevent: artifact.progress\ndata: {data}\n\n"
                previous = event_id
            else:
                yield ": keepalive\n\n"
            if artifact["job_id"] is None or artifact["state"] in {"ready", "cancelled", "failed"}:
                break
            await asyncio.sleep(1)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def stream_audio(request: Request, nb: str, artifact_id: str) -> Response:
    reg = registry(request)
    async with reg.connection(nb) as conn:
        part = await studio.audio_part(conn, artifact_id)
    if not part:
        raise APIError(
            404, "audio_unavailable", "Audio is not ready; the script may still be available"
        )
    total = part["bytes"]
    start, end, status = 0, total, 200
    value = request.headers.get("range")
    if value:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
        if match and (match[1] or match[2]):
            if match[1] and match[2] and int(match[1]) > int(match[2]):
                # Inverted range (e.g. bytes=5-2) is syntactically invalid per RFC 9110 §14.1.2;
                # ignore the Range header and serve the whole body.
                pass
            elif not match[1]:
                suffix = int(match[2])
                if suffix == 0 or total == 0:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
                start = max(0, total - suffix)
                end = total
                status = 206
            else:
                first = int(match[1])
                if first >= total or total == 0:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
                start = first
                end = min(total, int(match[2]) + 1) if match[2] else total
                status = 206
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start),
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="studio-{artifact_id}.{part["format"]}"',
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{total}"
    if request.method == "HEAD":
        return Response(b"", status_code=status, media_type=part["media_type"], headers=headers)

    part_sha = part["sha256"]
    slice_size = 512 * 1024

    async def _read_slice(offset: int, stop: int) -> bytes:
        pieces: list[bytes] = []
        async with reg.connection(nb) as conn:
            async for piece in blobs.stream(
                conn, part_sha, chunk_size=stop - offset, start=offset, end=stop
            ):
                pieces.append(piece)
        return b"".join(pieces)

    async def data() -> AsyncIterator[bytes]:
        offset = start
        while offset < end:
            stop = min(end, offset + slice_size)
            chunk = await protected(_read_slice(offset, stop))
            if not chunk:
                break
            offset += len(chunk)
            yield chunk

    return StreamingResponse(
        data(), status_code=status, media_type=part["media_type"], headers=headers
    )


@router.get("/{artifact_id}/audio")
@router.head("/{artifact_id}/audio", include_in_schema=False)
async def audio(request: Request, nb: str, artifact_id: str, actor: ReadActor) -> Response:
    await ready(request, nb)
    return await stream_audio(request, nb, artifact_id)


@router.get("/{artifact_id}/export")
async def export(
    nb: str, artifact_id: str, conn: DB, actor: ReadActor, format: str = "markdown"
) -> Response:
    artifact = await studio.get(conn, artifact_id)
    data, media, extension = render.export(artifact, format, slug=nb)
    return Response(
        data,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="studio-{artifact_id}.{extension}"',
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/{artifact_id}/note",
    status_code=202,
    response_model=StudioSavedNote,
    response_model_exclude_none=True,
)
async def save_note(nb: str, artifact_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    artifact = await studio.lock_note(conn, artifact_id)
    if artifact["note_source_id"] and await studio.note_alive(conn, artifact["note_source_id"]):
        return {"source_id": artifact["note_source_id"], "duplicate": True}
    if artifact["state"] != "ready":
        raise APIError(409, "artifact_not_ready", "Wait for the artifact to finish")
    result = await ingest.create(
        conn,
        SourceCreate(
            kind="note",
            title=artifact["title"],
            provenance="derived",
            media_type="text/markdown",
            created_by=actor,
            metadata={"studio_artifact_id": artifact_id, "citations": artifact["citations"]},
        ),
        render.markdown(artifact, slug=nb).encode(),
    )
    await studio.note_id(conn, artifact_id, result["source"]["id"])
    return {
        "source_id": result["source"]["id"],
        "job_id": result["job"].id if result["job"] else None,
    }


@router.post("/{artifact_id}/schedule")
async def schedule(artifact_id: str, body: ScheduleBody, conn: DB, actor: WriteActor) -> Any:
    artifact = await studio.get(conn, artifact_id, steps=False)
    if body.weekday is not None and body.spec.daily_at is None:
        raise ValueError("Weekly schedules need daily_at and a weekday (Monday=0)")
    prev_params = artifact.get("parameters") or {}
    clean_params = {k: prev_params[k] for k in studio.CONTENT_PARAM_KEYS if k in prev_params}
    request = {
        "kind": artifact["kind"],
        "title": artifact["title"],
        "language": artifact["language"],
        "parameters": clean_params,
    }
    short_name = studio._strip_studio_prefix(body.name)
    full_name = studio._full_schedule_name(short_name)
    return await schedules.upsert(
        conn,
        full_name,
        "studio.scheduled",
        body.spec,
        {
            "name": short_name,
            "artifact_id": artifact_id,
            "request": request,
            "weekday": body.weekday,
            "timezone": body.spec.timezone,
            "changed_only": body.changed_only,
            "paused_reason": None,
            "consecutive_failures": 0,
        },
        enabled=body.enabled,
    )
