"""Multipart staging must leave notebook writers free and disk reads off the loop."""

import asyncio
import io
import json
import threading

import oracledb
from conftest import Sandbox, present
from test_api_exposure import client_for
from test_publish import BASE, body, credential, receipt_row

from glm.db.sql import one, transaction
from glm.ingest import publish_service
from glm.ingest.publish_models import Declaration
from glm.jobs.handlers import ingest as ingest_handler
from glm.jobs.worker import Worker
from glm.store import blobs, chunks, ingestion, jobs, tokens


async def test_multipart_lob_upload_precedes_notebook_lock(db: Sandbox, monkeypatch):
    headers = await credential(db)
    original = oracledb.AsyncLOB.write
    probes = 0

    async def unlocked_upload(lob, data, offset=1):
        nonlocal probes
        async with db.connection() as probe, transaction(probe):
            await one(probe, "select id from notebook for update nowait")
        probes += 1
        return await original(lob, data, offset)

    descriptor = body()
    descriptor.pop("text")
    monkeypatch.setattr(oracledb.AsyncLOB, "write", unlocked_upload)
    async with client_for(db) as client:
        response = await client.put(
            BASE + "/documents/upload",
            headers=headers,
            files={
                "document": (None, json.dumps(descriptor)),
                "file": ("report.md", b"evidence " * 140000),
            },
        )
        assert response.status_code == 202, response.text
        assert probes >= 2
        monkeypatch.setattr(oracledb.AsyncLOB, "write", original)
        receipt = await receipt_row(db, response.json()["receipt"])
        worker = Worker(db.registry)
        assert await worker.tick() == 1
        try:
            # Normal completion, not the separate 20-second shutdown grace.
            async with asyncio.timeout(60):
                await asyncio.gather(*worker.tasks[db.slug])
        finally:
            await worker.drain()
        async with db.connection() as conn:
            job = present(await jobs.get(conn, receipt["job_id"]))
            assert job.state == "succeeded", job.last_error
            version = present(await ingestion.version(conn, receipt["source_id"]))
            assert await blobs.get(conn, version["raw_sha256"]) == b"evidence " * 140000
            assert version["text_content"] == ("evidence " * 140000).rstrip()
            passages = await chunks.list_version(conn, receipt["source_id"], 1)
            assert "".join(part.text_content for part in passages) == version["text_content"]


async def test_worker_renews_lease_while_chunking(db: Sandbox, monkeypatch):
    headers = await credential(db)
    entered, release = threading.Event(), threading.Event()
    original = ingest_handler.chunk_text

    def held_chunking(*args, **kwargs):
        entered.set()
        assert release.wait(10), "chunking blocked worker heartbeat and observer"
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest_handler, "chunk_text", held_chunking)
    async with client_for(db) as client:
        response = await client.put(BASE + "/documents/heartbeat", headers=headers, json=body())
        assert response.status_code == 202, response.text
        receipt = await receipt_row(db, response.json()["receipt"])
        worker = Worker(db.registry)
        assert await worker.tick() == 1
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            async with db.connection() as conn:
                first = present(await jobs.get(conn, receipt["job_id"]))
            assert first.state == "running" and first.lease_until is not None
            async with asyncio.timeout(5):
                while True:
                    async with db.connection() as conn:
                        current = present(await jobs.get(conn, receipt["job_id"]))
                    assert current.state == "running"
                    if current.lease_until and current.lease_until > first.lease_until:
                        break
                    await asyncio.sleep(0.05)
        finally:
            release.set()
            await worker.drain()
        async with db.connection() as conn:
            job = present(await jobs.get(conn, receipt["job_id"]))
            assert job.state == "succeeded", job.last_error


async def test_publish_spool_reads_run_off_event_loop(db: Sandbox):
    headers = await credential(db)
    loop_thread = threading.get_ident()

    class CheckedSpool(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert threading.get_ident() != loop_thread, "disk read on event loop"
            return super().read(size)

    data = b"publisher evidence"
    descriptor = body()
    descriptor.pop("text")
    async with db.connection() as conn, transaction(conn):
        token = await tokens.verify(conn, headers["Authorization"].removeprefix("Bearer "))
        assert token is not None
        result = await publish_service.put(
            conn,
            token,
            "thread",
            Declaration.model_validate(descriptor),
            CheckedSpool(data),
            "file",
            publish_service.prepare(data),
        )
        assert result.status == 202 and result.body["receipt"]
