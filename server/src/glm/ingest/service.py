"""Short source-creation/edit transactions shared by HTTP and CLI."""

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from glm.api.errors import APIError
from glm.config import Settings
from glm.db.sql import Connection, one
from glm.dto import Job, JsonObject, SourceCreate, SourcePatch, now, utc
from glm.ingest.fetch import canonical_url
from glm.ingest.settings import IngestSettings
from glm.store import audit, blobs, ingestion, jobs, publish_control, sources


async def enqueue(
    conn: Connection,
    source_id: str,
    sha: str | None,
    media: str | None,
    reason: str,
    actor: str | None = None,
) -> Job:
    job = await jobs.enqueue(
        conn,
        "source.ingest",
        {"source_id": source_id, "raw_sha256": sha, "media_type": media, "reason": reason},
        dedupe_key=f"source.ingest:{source_id}:{sha or 'fetch'}",
        created_by=actor,
    )
    if reason == "reprocess" and job.payload.get("reason") != "reprocess":
        # A same-byte refresh/update can skip embedding. Do not let dedupe weaken
        # an explicit rebuild; its replacement fences any running older attempt.
        await jobs.cancel(conn, job.id)
        return await enqueue(conn, source_id, sha, media, reason, actor)
    return job


@asynccontextmanager
async def stage_upload(
    data: bytes | AsyncIterable[bytes] | blobs.StagedBlob,
) -> AsyncIterator[blobs.StagedBlob]:
    if isinstance(data, blobs.StagedBlob):
        yield data
        return

    async def limited() -> AsyncIterator[bytes]:
        total = 0
        limit = IngestSettings().max_bytes
        if isinstance(data, bytes):
            if len(data) > limit:
                raise APIError(413, "upload_too_large", "Source exceeds GLM_MAX_UPLOAD_MB")
            yield data
        else:
            async for part in data:
                total += len(part)
                if total > limit:
                    raise APIError(413, "upload_too_large", "Source exceeds GLM_MAX_UPLOAD_MB")
                yield part

    async with blobs.stage(limited()) as staged:
        yield staged


@asynccontextmanager
async def stage_path(path: Path) -> AsyncIterator[blobs.StagedBlob]:
    directory = Settings().spool_dir.expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    with tempfile.TemporaryFile(dir=directory) as spool:

        def read_all() -> tuple[str, int]:
            limit = IngestSettings().max_bytes
            digest, total = hashlib.sha256(), 0
            with path.open("rb") as file:
                while part := file.read(1024 * 1024):
                    total += len(part)
                    if total > limit:
                        raise APIError(413, "upload_too_large", "Source exceeds GLM_MAX_UPLOAD_MB")
                    spool.write(part)
                    digest.update(part)
            return digest.hexdigest(), total

        sha, length = await asyncio.to_thread(read_all)
        yield blobs.StagedBlob(spool=spool, sha256=sha, byte_size=length)


async def create(
    conn: Connection,
    value: SourceCreate,
    data: bytes | AsyncIterable[bytes] | blobs.StagedBlob | None = None,
) -> dict[str, Any]:
    if value.kind == "url":
        value.origin_uri = canonical_url(value.origin_uri or "")
    if data is None:
        await ingestion.lock_notebook(conn)
        source, duplicate = await ingestion.duplicate_create(conn, value, None)
        job = (
            None
            if duplicate
            else await enqueue(conn, source.id, None, value.media_type, "create", value.created_by)
        )
        return {
            "source": await ingestion.detail(conn, source.id),
            "job": job,
            "duplicate": duplicate,
        }
    async with stage_upload(data) as staged:
        await ingestion.lock_notebook(conn)
        sha = (await blobs.put_staged(conn, staged, value.media_type)).sha256
        source, duplicate = await ingestion.duplicate_create(conn, value, sha)
        job = (
            None
            if duplicate
            else await enqueue(conn, source.id, sha, value.media_type, "create", value.created_by)
        )
        return {
            "source": await ingestion.detail(conn, source.id),
            "job": job,
            "duplicate": duplicate,
        }


async def edit(
    conn: Connection,
    source_id: str,
    text: str,
    title: str | None,
    actor: str | None,
    *,
    title_supplied: bool = False,
) -> dict[str, Any]:
    source = await ingestion.lock_source(conn, source_id)
    if source["metadata"].get("managed_by"):
        raise APIError(
            409, "source_managed", "This note is managed by an outside application; edit it there"
        )
    if source["kind"] not in {"note", "text"}:
        raise APIError(409, "source_not_editable", "Only text and note sources can be edited")
    if len(text.encode()) > IngestSettings().max_bytes:
        raise APIError(413, "upload_too_large", "Source exceeds GLM_MAX_UPLOAD_MB")
    await publish_control.hold_source(conn, source_id, "owner_modified", actor or "system:source")
    normalized_title = title.strip() if isinstance(title, str) and title.strip() else None
    if title_supplied or normalized_title is not None:
        next_metadata = dict(source["metadata"])
        if normalized_title:
            next_metadata["title_origin"] = "given"
        else:
            next_metadata.pop("title_origin", None)
        await sources.update(
            conn,
            source_id,
            SourcePatch(
                title=normalized_title,
                metadata=next_metadata,
            ),
        )
    media = (
        source["media_type"]
        if source["media_type"] in {"text/plain", "text/markdown"}
        else "text/markdown"
    )
    blob = await blobs.put(conn, text.encode(), media)
    job = await enqueue(conn, source_id, blob.sha256, media, "update", actor)
    return {"source": await ingestion.detail(conn, source_id), "job": job}


async def refresh(conn: Connection, source_id: str, actor: str | None = None) -> Job:
    source = await sources.get(conn, source_id)
    if source is None:
        raise KeyError(source_id)
    if source.kind == "url":
        return await enqueue(conn, source_id, None, None, "refresh", actor)
    return await reprocess(conn, source_id, actor)


async def reprocess(conn: Connection, source_id: str, actor: str | None = None) -> Job:
    """Re-extract retained bytes, including URLs; never silently fetch a newer original."""
    source = await ingestion.lock_source(conn, source_id)
    if pending := await ingestion.defer_reprocess(conn, source_id, actor):
        return pending
    try:
        raw = await ingestion.raw_info(conn, source_id, None)
    except (KeyError, ingestion.RawReleased) as exc:
        raise APIError(
            409,
            "source_raw_missing",
            "No original bytes are stored; refresh or upload the source first",
        ) from exc
    media = await ingestion.original_media(conn, source_id, raw["raw_sha256"])
    return await enqueue(
        conn, source_id, raw["raw_sha256"], media or source["media_type"], "reprocess", actor
    )


async def reprocess_all(conn: Connection, actor: str | None = None) -> Job:
    return await jobs.enqueue(
        conn,
        "notebook.reprocess",
        await ingestion.reprocess_snapshot(conn),
        dedupe_key="notebook.reprocess",
        created_by=actor,
    )


def maintain_dedupe_key(at: datetime | None = None) -> str:
    return f"ingest.maintain:{utc(at or now()).strftime('%Y-%m-%d')}"


async def enqueue_maintain(
    conn: Connection,
    actor: str | None = None,
    *,
    payload: JsonObject | None = None,
    force: bool = False,
) -> Job:
    await ingestion.ensure_maintain_schedule(conn)
    key = maintain_dedupe_key()
    if not force:
        row = await one(
            conn,
            """select * from jobs where kind='ingest.maintain' and dedupe_key=:d
            and state in ('queued','running','succeeded')
            order by id desc fetch first 1 row only""",
            {"d": key},
        )
        if row is not None:
            return Job.model_validate(row)
    return await jobs.enqueue(
        conn,
        "ingest.maintain",
        payload or {},
        dedupe_key=key,
        created_by=actor or "system:maintain",
    )


async def approve(conn: Connection, source_id: str, version: int, actor: str) -> dict[str, Any]:
    try:
        source = await ingestion.lock_source(conn, source_id)
    except KeyError as exc:
        raise APIError(404, "source_not_found", f"Source {source_id} not found") from exc
    if source["provenance"] != "derived":
        raise APIError(409, "source_not_derived", "Only derived sources can be approved")
    if source["current_version"] is None or version != source["current_version"]:
        raise APIError(
            409, "version_not_current", "Only the current version of a source can be approved"
        )
    if source["approved_version"] != version:
        await sources.set_approval(conn, source_id, version, actor, "owner")
        await audit.append(
            conn,
            actor,
            "source.approve",
            target_kind="source",
            target_id=source_id,
            detail={"version": version, "via": "owner"},
        )
    return await ingestion.detail(conn, source_id)


async def unapprove(conn: Connection, source_id: str, actor: str) -> dict[str, Any]:
    try:
        source = await ingestion.lock_source(conn, source_id)
    except KeyError as exc:
        raise APIError(404, "source_not_found", f"Source {source_id} not found") from exc
    if source["approved_version"] is not None:
        await sources.clear_approval(conn, source_id)
        await audit.append(
            conn,
            actor,
            "source.unapprove",
            target_kind="source",
            target_id=source_id,
            detail={"version": source["approved_version"], "via": source["approved_via"]},
        )
    return await ingestion.detail(conn, source_id)
