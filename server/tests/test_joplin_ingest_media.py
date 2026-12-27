"""Media type changes for the same source bytes use the latest queued request."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from conftest import Sandbox, present
from test_ingest_pipeline import work
from test_joplin import client as client
from test_joplin import drain, note, put

from glm.db.sql import one, rows, transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.store import ingestion, jobs, sources
from glm.store import joplin as joplin_store


async def test_joplin_same_bytes_changed_markup_supersedes_queued_ingest(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    ident = uuid4().hex
    body = "<b>Important evidence</b>"
    await put(client, f"{ident}.md", note(ident, body, markup_language=1))
    await drain(db)
    async with db.connection() as conn:
        source_id = present(await joplin_store.link(conn, ident))["source_id"]
        initial = await rows(conn, "select * from jobs where kind='source.ingest'")
        assert len(initial) == 1
        old = initial[0]
        assert old["state"] == "queued"
        assert old["payload"]["media_type"] == "text/markdown"

    await put(client, f"{ident}.md", note(ident, body, markup_language=2))
    await drain(db)
    async with db.connection() as conn:
        queued = await rows(conn, "select * from jobs where kind='source.ingest' order by id")
        assert len(queued) == 2
        replaced = next(row for row in queued if row["id"] == old["id"])
        current = next(row for row in queued if row["id"] != old["id"])
        assert replaced["state"] == "cancelled"
        assert current["state"] == "queued"
        assert current["payload"]["source_id"] == source_id
        assert current["payload"]["raw_sha256"] == old["payload"]["raw_sha256"]
        assert current["payload"]["media_type"] == "text/html"
        assert current["dedupe_key"] == old["dedupe_key"]
        source = present(
            await one(conn, "select latest_ingest_job from sources where id=:id", {"id": source_id})
        )
        assert source["latest_ingest_job"] == current["id"]

    await work(db)
    async with db.connection() as conn:
        version = await ingestion.version(conn, source_id)
        assert version["extractor"] == "html-v3"
        assert version["text_content"].strip() == "**Important evidence**"


async def test_ingest_service_replaces_only_different_queued_media(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="file", title="evidence", media_type="text/markdown"),
            b"<b>evidence</b>",
        )
        old = present(created["job"])
        source_id = created["source"]["id"]
        sha = old.payload["raw_sha256"]
        duplicate = await service.enqueue(conn, source_id, sha, "text/markdown", "update")
        assert duplicate.id == old.id
        replacement = await service.enqueue(conn, source_id, sha, "text/html", "update")
        assert replacement.id != old.id
        assert replacement.payload["media_type"] == "text/html"
        assert present(await jobs.get(conn, old.id)).state == "cancelled"


async def test_running_ingest_is_not_cancelled_for_a_media_change(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="file", title="evidence", media_type="text/markdown"),
            b"<b>evidence</b>",
        )
        old = present(created["job"])
        running = present(await jobs.claim(conn, "test-media", kinds={"source.ingest"}))
        assert running.id == old.id
        result = await service.enqueue(
            conn, created["source"]["id"], old.payload["raw_sha256"], "text/html", "update"
        )
        assert result.id == old.id
        assert present(await jobs.get(conn, old.id)).state == "running"


async def test_claim_racing_with_media_change_is_not_cancelled(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="file", title="evidence", media_type="text/markdown"),
            b"<b>evidence</b>",
        )
        old = present(created["job"])
        source_id = created["source"]["id"]

    claimed = asyncio.Event()
    release_claim = asyncio.Event()

    async def claim() -> None:
        async with db.connection() as conn, transaction(conn):
            job = present(await jobs.claim(conn, "test-media-race", kinds={"source.ingest"}))
            assert job.id == old.id
            claimed.set()
            await release_claim.wait()

    async def enqueue() -> str:
        async with db.connection() as conn, transaction(conn):
            job = await service.enqueue(
                conn, source_id, old.payload["raw_sha256"], "text/html", "update"
            )
            return job.id

    claim_task = asyncio.create_task(claim())
    enqueue_task: asyncio.Task[str] | None = None
    result: str | None = None
    try:
        await asyncio.wait_for(claimed.wait(), timeout=10)
        enqueue_task = asyncio.create_task(enqueue())
        done, _ = await asyncio.wait({enqueue_task}, timeout=0.2)
        assert not done
    finally:
        release_claim.set()
        await claim_task
        if enqueue_task is not None:
            result = await asyncio.wait_for(enqueue_task, timeout=10)
    assert result == old.id
    async with db.connection() as conn:
        assert present(await jobs.get(conn, old.id)).state == "running"


@pytest.mark.parametrize(
    ("old_media", "new_media"),
    [(None, "text/html"), ("text/markdown", None), ("", "text/html"), ("text/markdown", "")],
)
async def test_unspecified_media_keeps_existing_job(
    db: Sandbox, old_media: str | None, new_media: str | None
) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="file", title="evidence", media_type=old_media),
            b"<b>evidence</b>",
        )
        old = present(created["job"])
        result = await service.enqueue(
            conn, created["source"]["id"], old.payload["raw_sha256"], new_media, "update"
        )
        assert result.id == old.id
        assert present(await jobs.get(conn, old.id)).state == "queued"


async def test_fetch_without_known_bytes_keeps_existing_job(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn,
            SourceCreate(kind="url", title="evidence", origin_uri="https://example.test/evidence"),
        )
        old = await service.enqueue(conn, source.id, None, "text/markdown", "create")
        result = await service.enqueue(conn, source.id, None, "text/html", "update")
        assert result.id == old.id
        assert present(await jobs.get(conn, old.id)).state == "queued"
