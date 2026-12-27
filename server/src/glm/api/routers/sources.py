"""Source CRUD and citation reads; long extraction/embedding work always uses the queue."""

import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from glm.api.deps import DB, Owner, ReadActor, WriteActor, notebook_transaction, ready, registry
from glm.api.errors import APIError, response
from glm.browser.content import enrich_structure
from glm.db.sql import transaction
from glm.dto import (
    Chunk,
    Job,
    Page,
    Provenance,
    SourceCreate,
    SourceFilters,
    SourcePatch,
    SourceStatus,
)
from glm.ingest import service
from glm.ingest.api_models import (
    ApproveBody,
    ChunkDetail,
    ChunkView,
    ContentView,
    CreatedSource,
    EditBody,
    PatchBody,
    SourceBody,
    SourceView,
    VersionView,
)
from glm.ingest.upload import multipart
from glm.store import blobs, chunks, ingestion, notebook, notes, sources

router = APIRouter(prefix="/notebooks/{nb}", tags=["sources"])
Limit = Annotated[int, Query(ge=1, le=200)]


class _RawResponse(StreamingResponse):
    """Open the original before sending success headers; close on every exit."""

    def __init__(self, stream: AsyncGenerator[bytes, None], **kwargs: Any) -> None:
        self._raw_stream = stream
        super().__init__(stream, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with aclosing(self._raw_stream):
            try:
                first = await anext(self._raw_stream, b"")
            except KeyError as exc:
                raise APIError(
                    410,
                    "source_raw_released",
                    "The original of this version is no longer kept; its text is.",
                ) from exc

            async def body() -> AsyncIterator[bytes]:
                if first:
                    yield first
                async for part in self._raw_stream:
                    yield part

            self.body_iterator = body()
            await super().__call__(scope, receive, send)


@router.post("/sources", response_model=CreatedSource, status_code=202)
async def create(
    body: SourceBody, conn: DB, actor: WriteActor, response: Response
) -> dict[str, Any]:
    result = await service.create(
        conn,
        SourceCreate(
            kind=body.kind,
            title=body.title,
            provenance=body.provenance,
            origin_uri=body.url if body.kind == "url" else None,
            media_type=body.media_type if body.kind != "url" else None,
            metadata={"title_origin": "given"} if body.title and body.title.strip() else {},
            created_by=actor,
        ),
        body.text.encode() if body.kind != "url" and body.text is not None else None,
    )
    if result["duplicate"]:
        response.status_code = 200
    return result


@router.post(
    "/sources/upload",
    response_model=CreatedSource,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "title": {"type": "string"},
                        },
                    }
                }
            },
        }
    },
)
async def upload(
    request: Request, nb: str, actor: WriteActor, response: Response
) -> dict[str, Any]:
    await ready(request, nb)
    async with multipart(request) as (file, filename, media, title):

        async def parts() -> AsyncIterator[bytes]:
            while part := file.read(1024 * 1024):
                yield part

        async with (
            service.stage_upload(parts()) as staged,
            registry(request).connection(nb) as conn,
            transaction(conn),
        ):
            result = await service.create(
                conn,
                SourceCreate(
                    kind="file",
                    title=title,
                    media_type=media,
                    created_by=actor,
                    metadata={
                        "filename": filename,
                        **({"title_origin": "given"} if title and title.strip() else {}),
                    },
                ),
                staged,
            )
        if result["duplicate"]:
            response.status_code = 200
        return result


@router.get("/sources", response_model=Page[SourceView])
async def listing(
    conn: DB,
    actor: ReadActor,
    kind: str | None = None,
    status: SourceStatus | None = None,
    provenance: Provenance | None = None,
    enabled: bool | None = None,
    q: str | None = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    return await ingestion.listing(
        conn,
        SourceFilters(kind=kind, status=status, provenance=provenance, enabled=enabled),
        q,
        limit,
        cursor,
    )


@router.post("/sources/reprocess", response_model=dict[str, Job], status_code=202)
async def reprocess_all(
    conn: DB,
    actor: WriteActor,
    all_sources: Annotated[bool, Query(alias="all")] = False,
) -> dict[str, Any]:
    if not all_sources:
        raise APIError(422, "reprocess_all_required", "Set all=true to reprocess this notebook")
    return {"job": await service.reprocess_all(conn, actor)}


@router.get("/sources/{source_id}", response_model=SourceView)
async def detail(source_id: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    return await ingestion.detail(conn, source_id)


@router.patch("/sources/{source_id}", response_model=SourceView)
async def patch(source_id: str, body: PatchBody, conn: DB, actor: WriteActor) -> dict[str, Any]:
    await ingestion.patch(conn, source_id, SourcePatch(**body.model_dump(exclude_unset=True)))
    return await ingestion.detail(conn, source_id)


@router.put("/sources/{source_id}/text", response_model=CreatedSource, status_code=202)
async def edit(
    source_id: str, body: EditBody, conn: DB, actor: WriteActor
) -> dict[str, Any] | JSONResponse:
    conflict = await notes.prepare_edit(
        conn,
        source_id,
        body.text,
        body.base_version,
        body.base_revision,
        "base_revision" in body.model_fields_set,
    )
    if conflict:
        return JSONResponse(conflict, status_code=409, media_type="application/problem+json")
    return await service.edit(
        conn,
        source_id,
        body.text,
        body.title,
        actor,
        title_supplied="title" in body.model_fields_set,
    )


@router.delete("/sources/{source_id}", status_code=204)
async def delete(
    request: Request, nb: str, source_id: str, actor: WriteActor, purge: bool = False
) -> Response:
    # A citation opened immediately after a 204 must already see the deletion.
    async with notebook_transaction(request, nb) as conn:
        await ingestion.delete(conn, source_id, purge, actor=actor)
    return Response(status_code=204)


@router.post("/sources/{source_id}/approve", response_model=SourceView)
async def approve(source_id: str, body: ApproveBody, actor: Owner, conn: DB) -> dict[str, Any]:
    return await service.approve(conn, source_id, body.version, actor)


@router.delete("/sources/{source_id}/approve", response_model=SourceView)
async def unapprove(source_id: str, actor: Owner, conn: DB) -> dict[str, Any]:
    return await service.unapprove(conn, source_id, actor)


@router.post("/sources/{source_id}/refresh", response_model=dict[str, Job], status_code=202)
async def refresh(source_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return {"job": await service.refresh(conn, source_id, actor)}


@router.post("/sources/{source_id}/reprocess", response_model=dict[str, Job], status_code=202)
async def reprocess(source_id: str, conn: DB, actor: WriteActor) -> dict[str, Any]:
    return {"job": await service.reprocess(conn, source_id, actor)}


@router.get("/sources/{source_id}/versions", response_model=Page[VersionView])
async def versions(source_id: str, conn: DB, actor: ReadActor) -> dict[str, Any]:
    await ingestion.detail(conn, source_id)
    return {"items": await ingestion.versions(conn, source_id)}


@router.get("/sources/{source_id}/content", response_model=ContentView)
async def content(
    source_id: str,
    conn: DB,
    actor: ReadActor,
    version: Annotated[int | None, Query(ge=1)] = None,
    start: Annotated[int, Query(ge=0)] = 0,
    end: Annotated[int | None, Query(ge=0)] = None,
    expected_notebook_id: str | None = None,
) -> dict[str, Any]:
    if expected_notebook_id is not None:
        current = await notebook.get(conn)
        if current is None or current.id != expected_notebook_id:
            raise APIError(409, "notebook_identity_mismatch", "The notebook identity has changed.")
    value = await ingestion.version(conn, source_id, version)
    text = value["text_content"] or ""
    stop = min(len(text), start + 200000) if end is None else end
    if not 0 <= start <= stop <= len(text) or stop - start > 200000:
        raise APIError(
            422,
            "invalid_range",
            "Character range must be within the source and at most 200000 code points",
        )
    return {
        "source_id": source_id,
        "version": value["version"],
        "start": start,
        "end": stop,
        "total_chars": len(text),
        "text": text[start:stop],
        "structure": enrich_structure(
            text,
            start,
            value["structure"],
            value.get("extractor"),
            value.get("raw_media_type"),
            end=stop,
        ),
    }


@router.get("/sources/{source_id}/raw")
async def raw(
    source_id: str,
    request: Request,
    nb: str,
    actor: ReadActor,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    await ready(request, nb)
    reg = registry(request)
    async with reg.connection(nb) as conn:
        try:
            info = await ingestion.raw_info(conn, source_id, version)
        except ingestion.RawReleased as exc:
            raise APIError(
                410,
                "source_raw_released",
                "The original of this version is no longer kept; its text is.",
            ) from exc
        source = await sources.get(conn, source_id)
    assert source is not None
    total = info["raw_bytes"]
    start, end, status = 0, total, 200
    value = request.headers.get("range")
    if value:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
        valid = bool(match and (match[1] or match[2]) and total)
        if valid and match:
            start = int(match[1]) if match[1] else max(0, total - int(match[2]))
            end = min(total, int(match[2]) + 1) if match[1] and match[2] else total
            valid = start < end and start < total
        if not valid:
            result = response(
                APIError(416, "invalid_range", "Requested byte range is unsatisfiable").problem
            )
            result.headers["Content-Range"] = f"bytes */{total}"
            return result
        status = 206
    filename = str(source.metadata.get("filename") or source.title or "source")[:255]
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "source"
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start),
        "Content-Disposition": (
            f"inline; filename=\"{safe}\"; filename*=UTF-8''{quote(filename, safe='')}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{total}"

    async def stream() -> AsyncGenerator[bytes, None]:
        async with reg.connection(nb) as conn:
            async with aclosing(
                blobs.stream(conn, info["raw_sha256"], start=start, end=end)
            ) as parts:
                async for part in parts:
                    yield part

    return _RawResponse(
        stream(),
        status_code=status,
        media_type=info["raw_media_type"] or "application/octet-stream",
        headers=headers,
    )


@router.get("/sources/{source_id}/chunks", response_model=Page[ChunkView])
async def source_chunks(
    source_id: str,
    conn: DB,
    actor: ReadActor,
    version: Annotated[int | None, Query(ge=1)] = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    value = await ingestion.version(conn, source_id, version)
    return await ingestion.chunk_page(conn, source_id, value["version"], limit, cursor)


def chunk_view(chunk: Chunk) -> dict[str, Any]:
    return {**chunk.model_dump(), "text": chunk.text_content}


@router.get("/chunks/{chunk_id}", response_model=ChunkDetail)
async def chunk_detail(
    chunk_id: str, conn: DB, actor: ReadActor, neighbors: Annotated[int, Query(ge=0, le=5)] = 0
) -> dict[str, Any]:
    chunk = await chunks.get(conn, chunk_id)
    if chunk is None:
        raise KeyError(chunk_id)
    source = await sources.get(conn, chunk.source_id)
    if source is None:
        raise KeyError(chunk.source_id)
    adjacent = await chunks.neighbours(conn, chunk_id, neighbors) if neighbors else []
    return {
        "chunk": chunk_view(chunk),
        "before": [chunk_view(c) for c in adjacent if c.ordinal < chunk.ordinal],
        "after": [chunk_view(c) for c in adjacent if c.ordinal > chunk.ordinal],
        "source": source,
    }
