"""Editor-specific projections, notebook attachments, and model insertion."""

import re
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field

from glm.answer.types import AskRequest
from glm.api.deps import DB, ReadActor, WriteActor, ready, registry
from glm.api.errors import APIError
from glm.api.routers.answers import ask
from glm.archive import links as archive_links
from glm.db.sql import transaction
from glm.dto import RequestBody, SourceCreate, SourcePatch
from glm.ingest import service
from glm.ingest.settings import IngestSettings
from glm.ingest.upload import multipart
from glm.notes.from_answer import DERIVED_MARKER, from_answer
from glm.notes.links import citations, parse_passage, passage_url
from glm.notes.settings import NotesSettings
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import blobs, ingestion, notes, sources

router = APIRouter(prefix="/notebooks/{nb}/notes", tags=["notes"])


class CreateNote(RequestBody):
    creation_key: str | None = Field(default=None, min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=1000)
    text: str = ""
    provenance: Literal["original", "derived"] = "original"


class PinNote(RequestBody):
    pinned: bool


class References(RequestBody):
    urls: list[str] = Field(max_length=500)


@router.get("/config")
async def configuration(actor: ReadActor) -> dict[str, str]:
    return {"public_url": NotesSettings().public_url.rstrip("/")}


@router.post("/references")
async def references(body: References, nb: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    resolved = await archive_links.targets(
        conn, "\n".join(f"[link]({url})" for url in body.urls), nb
    )
    targets = [(url, parse_passage(resolved.get(url, url), nb)) for url in body.urls]
    ids = list({str(target["source_id"]) for _, target in targets if target})
    titles = await notes.reference_titles(conn, ids)
    return {
        "items": [
            {
                "url": url,
                "source_id": target["source_id"],
                "title": titles.get(str(target["source_id"])),
                "available": str(target["source_id"]) in titles,
            }
            for url, target in targets
            if target
        ],
        "next_cursor": None,
    }


@router.get("")
async def listing(
    conn: DB,
    actor: ReadActor,
    q: Annotated[str, Query(max_length=200)] = "",
    sort: Literal["updated", "title", "oldest"] = "updated",
    cursor: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return await notes.listing(conn, q, sort, cursor, limit)


@router.post("", status_code=202)
async def create(body: CreateNote, conn: DB, actor: WriteActor) -> dict[str, Any]:
    await ingestion.lock_notebook(conn)
    if body.creation_key:
        existing = await notes.creation(conn, body.creation_key)
        if existing:
            return await notes.snapshot(conn, existing)
    data = body.text.encode()
    if len(data) > IngestSettings().max_bytes:
        raise APIError(413, "upload_too_large", "Note exceeds GLM_MAX_UPLOAD_MB")
    blob = await blobs.put(conn, data, "text/markdown")
    source = await sources.create(
        conn,
        SourceCreate(
            metadata={"notes_create_key": body.creation_key} if body.creation_key else {},
            kind="note",
            title=body.title.strip() if body.title and body.title.strip() else None,
            media_type="text/markdown",
            created_by=actor,
            provenance="derived" if DERIVED_MARKER in body.text else body.provenance,
        ),
    )
    await service.enqueue(conn, source.id, blob.sha256, "text/markdown", "create", actor)
    return await notes.snapshot(conn, source.id)


@router.post("/passages")
async def passages(
    request: Request, nb: str, body: SearchRequest, actor: ReadActor
) -> dict[str, Any]:
    await ready(request, nb)
    result = await search(registry(request), nb, body)
    hits = result.model_dump(mode="json")["hits"]
    for hit in hits:
        chunk = hit["chunk"]
        hit["url"] = passage_url(
            nb, chunk["source_id"], chunk["version"], chunk["char_start"], chunk["char_end"]
        )
    return {"items": hits, "next_cursor": None}


@router.post("/ask")
async def ask_here(
    request: Request, nb: str, body: AskRequest, actor: WriteActor
) -> dict[str, str]:
    # Reuse the process's Answers instance and its generation limiter; no DB dependency.
    result = await ask(request, nb, body, actor)
    return {"markdown": from_answer(result.message, nb), "provenance": "derived"}


@router.get("/citing/{source_id}")
async def citing(source_id: str, nb: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    candidates = await notes.citing(conn, source_id)
    items = []
    resolved = await archive_links.targets(
        conn, "\n".join(r["text_content"] for r in candidates), nb
    )
    for row in candidates:
        text = archive_links.project(row.pop("text_content"), resolved)
        if any(c["source_id"] == source_id for c in citations(text, nb)):
            items.append(row)
    return {"items": items, "next_cursor": None}


@router.post("/attachments", status_code=201)
async def upload(request: Request, nb: str, actor: WriteActor) -> dict[str, str]:
    await ready(request, nb)
    async with multipart(request) as (file, filename, media, _title):
        file.seek(0, 2)
        if file.tell() > NotesSettings().notes_attachment_mb * 1024 * 1024:
            raise APIError(413, "upload_too_large", "Attachment exceeds GLM_NOTES_ATTACHMENT_MB")
        file.seek(0)
        signature = file.read(16)
        file.seek(0)
        detected = (
            "image/png"
            if signature.startswith(b"\x89PNG\r\n\x1a\n")
            else "image/jpeg"
            if signature.startswith(b"\xff\xd8\xff")
            else "image/gif"
            if signature.startswith((b"GIF87a", b"GIF89a"))
            else "image/webp"
            if signature.startswith(b"RIFF") and signature[8:12] == b"WEBP"
            else None
        )
        media = detected or (media if media and re.fullmatch(r"[\w.+-]+/[\w.+-]+", media) else None)
        if media and media.startswith("image/") and not detected:
            media = "application/octet-stream"
        media = media if media and len(media) <= 255 else "application/octet-stream"
        filename = filename.encode("utf-8")[:1000].decode("utf-8", "ignore")
        async with registry(request).connection(nb) as conn, transaction(conn):
            ident = await notes.put_attachment(conn, file, filename, media)
    address = f"/api/v1/notebooks/{quote(nb, safe='')}/notes/attachments/{ident}"
    return {
        "id": ident,
        "url": NotesSettings().public_url.rstrip("/") + address,
        "filename": filename,
        "media_type": media,
    }


@router.get("/attachments/{ident}")
async def attachment(ident: str, conn: DB, actor: ReadActor) -> Response:
    item = await notes.attachment(conn, ident)
    filename = item["filename"].replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "attachment"
    disposition = (
        "inline"
        if item["media_type"] in {"image/png", "image/jpeg", "image/gif", "image/webp"}
        else "attachment"
    )
    return Response(
        item["data"],
        media_type=item["media_type"],
        headers={
            "Content-Disposition": (
                f"{disposition}; filename=\"{safe}\"; filename*=UTF-8''{quote(filename, safe='')}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{source_id}")
async def detail(source_id: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    return await notes.snapshot(conn, source_id)


@router.patch("/{source_id}/pin")
async def pin(source_id: str, body: PinNote, conn: DB, actor: WriteActor) -> dict[str, Any]:
    await notes.snapshot(conn, source_id)
    await ingestion.patch(conn, source_id, SourcePatch(metadata={"notes_pinned": body.pinned}))
    return {"pinned": body.pinned}
