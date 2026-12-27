"""A restored Joplin source needs a new, fenced ingestion request."""

import asyncio
from typing import Literal
from uuid import uuid4

import httpx
import pytest
from conftest import Sandbox, present
from test_ingest_pipeline import claimed, finish, work
from test_joplin import client as client
from test_joplin import drain, note, put

from glm.db.sql import one, transaction
from glm.dto import SourceCreate
from glm.embed import FakeEmbedder
from glm.jobs.handlers.ingest import ingest
from glm.joplin import writeback
from glm.store import ingestion, jobs, sources
from glm.store import joplin as store


@pytest.mark.parametrize("provenance", ["original", "derived"])
async def test_purged_identical_server_published_note_recreates_source(
    client: httpx.AsyncClient, db: Sandbox, provenance: Literal["original", "derived"]
) -> None:
    db.registry.settings.lease_seconds = 60
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn,
            SourceCreate(
                kind="note", title="Published note", provenance=provenance, created_by="studio"
            ),
        )
        await sources.add_version(conn, source.id, "server body", [])
        assert await writeback.publish(conn, source.id)
        ident = present(await store.source_link(conn, source.id))["item_id"]
        original = present(await store.get_bytes(conn, f"{ident}.md"))
    await drain(db)
    response = await client.request(
        "DELETE",
        f"/api/v1/notebooks/test/sources/{source.id}?purge=true",
        headers={"Authorization": "Bearer test-owner"},
        auth=None,
    )
    assert response.status_code == 204, response.text
    async with db.connection() as conn, transaction(conn):
        link = present(await store.link(conn, ident))
        assert link["source_id"] is None and link["server_sha"]
        assert await store.get_bytes(conn, f"{ident}.md") == original
        await store.mark_all(conn)
    await drain(db)
    async with db.connection() as conn:
        link = present(await store.link(conn, ident))
        assert link["source_id"] is not None
        assert link["source_id"] != source.id
        restored = present(await sources.get(conn, link["source_id"]))
        assert restored.deleted_at is None and restored.provenance == provenance
        state = await ingestion.detail(conn, restored.id)
        assert state["job"] and state["job"]["state"] == "queued"
    await work(db)
    async with db.connection() as conn:
        assert (await ingestion.detail(conn, restored.id))["status"] == "ready"
        assert (await ingestion.version(conn, restored.id))["text_content"] == "server body"


@pytest.mark.parametrize("provenance", ["original", "derived"])
async def test_restoring_identical_server_published_note_requeues_ingest(
    client: httpx.AsyncClient, db: Sandbox, provenance: Literal["original", "derived"]
) -> None:
    db.registry.settings.lease_seconds = 60
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn,
            SourceCreate(
                kind="note", title="Published note", provenance=provenance, created_by="studio"
            ),
        )
        await sources.add_version(conn, source.id, "server body", [])
        assert await writeback.publish(conn, source.id)
        ident = present(await store.source_link(conn, source.id))["item_id"]
        original = present(await store.get_bytes(conn, f"{ident}.md"))
    await drain(db)
    trashed = original.replace(b"deleted_time: 0", b"deleted_time: 1")
    assert trashed != original
    await put(client, f"{ident}.md", trashed)
    await drain(db)
    async with db.connection() as conn:
        assert await sources.get(conn, source.id) is None
    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        restored = present(await sources.get(conn, source.id))
        assert restored.deleted_at is None and restored.provenance == provenance
        state = await ingestion.detail(conn, source.id)
        assert state["job"] and state["job"]["state"] == "queued"
    await work(db)
    async with db.connection() as conn:
        assert (await ingestion.detail(conn, source.id))["status"] == "ready"
        assert (await ingestion.version(conn, source.id))["text_content"] == "server body"


async def test_restore_requeues_ingest_that_finished_in_trash(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    db.registry.settings.lease_seconds = 60
    ident = uuid4().hex
    original = note(ident, "Restored evidence")
    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]

    await put(client, f"{ident}.md", note(ident, "Restored evidence", deleted_time=1))
    await drain(db)
    old = await claimed(db)
    assert await finish(old) == {"superseded": True}

    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        state = await ingestion.detail(conn, source_id)
        assert state["current_version"] is None
        assert state["job"] is not None
        assert state["job"]["id"] != old.job.id
        assert state["job"]["state"] == "queued"
    await work(db)
    async with db.connection() as conn:
        assert (await ingestion.detail(conn, source_id))["status"] == "ready"
        assert (await ingestion.version(conn, source_id))["text_content"] == "Restored evidence"


async def test_restore_fences_ingest_started_before_trash(
    client: httpx.AsyncClient, db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.registry.settings.lease_seconds = 60
    ident = uuid4().hex
    original = note(ident, "Running evidence")
    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]
    old = await claimed(db)
    started, release = asyncio.Event(), asyncio.Event()
    embed = FakeEmbedder.embed_documents

    async def pause(self, texts):
        if "Running evidence" in " ".join(texts):
            started.set()
            await release.wait()
        return await embed(self, texts)

    monkeypatch.setattr(FakeEmbedder, "embed_documents", pause)
    attempt = asyncio.create_task(ingest(old, old.job.payload))
    try:
        await asyncio.wait_for(started.wait(), 30)
        await put(client, f"{ident}.md", note(ident, "Running evidence", deleted_time=1))
        await drain(db)
        await put(client, f"{ident}.md", original)
        await drain(db)
        release.set()
        try:
            outcome = await asyncio.wait_for(attempt, 30)
        except jobs.LeaseLost:
            outcome = {"superseded": True}
        assert outcome == {"superseded": True}
        async with db.connection() as conn:
            state = await ingestion.detail(conn, source_id)
            assert state["current_version"] is None
            assert state["job"] is not None
            assert state["job"]["id"] != old.job.id
            assert present(await jobs.get(conn, old.job.id)).state == "cancelled"
        await work(db)
        async with db.connection() as conn:
            assert (await ingestion.version(conn, source_id))["text_content"] == "Running evidence"
    finally:
        release.set()
        if not attempt.done():
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)


@pytest.mark.parametrize("initially_ready", [False, True])
async def test_restoration_requests_ingest_for_the_new_life(
    client: httpx.AsyncClient, db: Sandbox, initially_ready: bool
) -> None:
    db.registry.settings.lease_seconds = 60
    ident = uuid4().hex
    original = note(ident, "Same bytes")
    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]
        first = present(
            await one(conn, "select latest_ingest_job from sources where id=:id", {"id": source_id})
        )["latest_ingest_job"]
    if initially_ready:
        await work(db)
    await put(client, f"{ident}.md", note(ident, "Same bytes", deleted_time=1))
    await drain(db)
    await put(client, f"{ident}.md", original)
    await drain(db)
    async with db.connection() as conn:
        state = await ingestion.detail(conn, source_id)
        assert state["job"] is not None
        assert state["job"]["id"] != first
        old = present(await jobs.get(conn, first))
        assert old.state == ("succeeded" if initially_ready else "cancelled")
    await work(db)
    async with db.connection() as conn:
        state = await ingestion.detail(conn, source_id)
        assert state["status"] == "ready"
        assert state["current_version"] == 1
