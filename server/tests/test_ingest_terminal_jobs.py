import asyncio

import pytest
from conftest import Sandbox, present
from test_api_exposure import client_for
from test_ingest_pipeline import claimed, finish
from test_publish import BASE, body, credential, receipt_row
from test_publish import finish as finish_published

from glm.db.sql import execute, transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.jobs.context import JobContext
from glm.jobs.handlers.ingest import ingest
from glm.jobs.worker import Worker
from glm.store import ingestion, jobs, sources


@pytest.mark.parametrize("terminal", ["cancel_queued", "cancel_running", "expire", "fail"])
@pytest.mark.parametrize("previous", [False, True])
async def test_latest_terminal_ingest_settles_source(
    db: Sandbox, terminal: str, previous: bool
) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Earlier evidence")
        source_id = created["source"]["id"]

    if previous:
        await finish(await claimed(db))
        async with db.connection() as conn, transaction(conn):
            await service.edit(conn, source_id, "New evidence", None, None)

    async with db.connection() as conn, transaction(conn):
        detail = await ingestion.detail(conn, source_id)
        job_id = detail["job"]["id"]
        attempt = None
        if terminal != "cancel_queued":
            await execute(conn, "update jobs set max_attempts=1 where id=:id", {"id": job_id})
            attempt = present(await jobs.claim(conn, "terminal-test", 60, kinds={"source.ingest"}))
            assert attempt.id == job_id
            await sources.set_status(conn, source_id, "processing")
        if terminal == "expire":
            await execute(
                conn,
                "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
                {"id": job_id},
            )
            assert await jobs.requeue_expired(conn) == 1
        elif terminal == "fail":
            assert attempt is not None
            await jobs.fail(conn, attempt, "Direct terminal failure")
            assert present(await jobs.get(conn, job_id)).state == "failed"
        else:
            assert (await jobs.cancel(conn, job_id)).state == "cancelled"

        detail = await ingestion.detail(conn, source_id)
        assert detail["status"] == "failed"
        if terminal == "fail":
            assert detail["status_detail"] == "Direct terminal failure"
        assert detail["job"] is None
        assert detail["current_version"] == (1 if previous else None)
        if previous:
            assert (await ingestion.version(conn, source_id))["text_content"] == "Earlier evidence"


@pytest.mark.parametrize("previous", [False, True])
async def test_heartbeat_failure_on_final_attempt_settles_source(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, previous: bool
) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Earlier evidence")
        source_id = created["source"]["id"]

    if previous:
        await finish(await claimed(db))
        async with db.connection() as conn, transaction(conn):
            await service.edit(conn, source_id, "New evidence", None, None)

    async with db.connection() as conn, transaction(conn):
        detail = await ingestion.detail(conn, source_id)
        job_id = detail["job"]["id"]
        await execute(conn, "update jobs set max_attempts=1 where id=:id", {"id": job_id})

    processing = asyncio.Event()
    original_progress = JobContext.progress

    async def stalled_progress(self: JobContext, info: dict) -> None:
        if info.get("stage") == "extract":
            processing.set()
            await asyncio.Event().wait()
        await original_progress(self, info)

    async def broken_heartbeat(ctx: JobContext) -> None:
        await processing.wait()
        raise RuntimeError("heartbeat connection lost")

    monkeypatch.setattr(JobContext, "progress", stalled_progress)
    worker = Worker(db.registry)
    monkeypatch.setattr(worker, "_heartbeat", broken_heartbeat)
    assert await worker.tick() == 1
    await worker.drain()

    async with db.connection() as conn:
        job = present(await jobs.get(conn, job_id))
        detail = await ingestion.detail(conn, source_id)
        assert job.state == "failed"
        assert detail["status"] == "failed"
        assert "heartbeat connection lost" in detail["status_detail"]
        assert detail["job"] is None
        assert detail["current_version"] == (1 if previous else None)
        if previous:
            assert (await ingestion.version(conn, source_id))["text_content"] == "Earlier evidence"


@pytest.mark.parametrize("terminal", ["cancel", "expire"])
async def test_superseded_terminal_ingest_does_not_settle_new_request(
    db: Sandbox, terminal: str
) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Old request")
        source_id = created["source"]["id"]
        old_id = created["job"].id
        await execute(conn, "update jobs set max_attempts=1 where id=:id", {"id": old_id})
        old = present(await jobs.claim(conn, "old-attempt", 60, kinds={"source.ingest"}))
        assert old.id == old_id
        await sources.set_status(conn, source_id, "processing")
        new = await service.edit(conn, source_id, "New request", None, None)
        new_id = new["job"].id
        if terminal == "expire":
            await execute(
                conn,
                "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
                {"id": old_id},
            )
            assert await jobs.requeue_expired(conn) == 1
        else:
            await jobs.cancel(conn, old_id)
        detail = await ingestion.detail(conn, source_id)
        assert detail["status"] == "pending"
        assert detail["job"]["id"] == new_id


async def test_nonterminal_lease_expiry_keeps_source_pending_for_retry(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Retry evidence")
        source_id = created["source"]["id"]
        job = present(await jobs.claim(conn, "retry-attempt", 60, kinds={"source.ingest"}))
        await sources.set_status(conn, source_id, "processing")
        await execute(
            conn,
            "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
            {"id": job.id},
        )
        assert await jobs.requeue_expired(conn) == 1
        detail = await ingestion.detail(conn, source_id)
        assert detail["status"] == "processing"
        assert detail["job"]["state"] == "queued"


async def test_cancel_and_source_status_roll_back_together(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Rollback evidence")
        source_id = created["source"]["id"]
        job_id = created["job"].id

    with pytest.raises(RuntimeError, match="rollback"):
        async with db.connection() as conn, transaction(conn):
            await jobs.cancel(conn, job_id)
            assert (await ingestion.detail(conn, source_id))["status"] == "failed"
            raise RuntimeError("rollback")

    async with db.connection() as conn:
        detail = await ingestion.detail(conn, source_id)
        assert detail["status"] == "pending"
        assert detail["job"]["id"] == job_id
        assert detail["job"]["state"] == "queued"


async def test_cancel_after_version_was_saved_keeps_ready_status(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), b"Saved evidence")
        source_id = created["source"]["id"]
    ctx = await claimed(db)
    await ingest(ctx, ctx.job.payload)
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, ctx.job.id)
        detail = await ingestion.detail(conn, source_id)
        assert detail["status"] == "ready"
        assert detail["current_version"] == 1
        assert (await ingestion.version(conn, source_id))["text_content"] == "Saved evidence"


@pytest.mark.parametrize("terminal", ["cancel", "expire"])
@pytest.mark.parametrize("previous", [False, True])
async def test_terminal_published_ingest_preserves_ready_version(
    db: Sandbox, terminal: str, previous: bool
) -> None:
    headers = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/report", headers=headers, json=body())).json()
        if previous:
            await finish_published(db, first["receipt"])
            accepted = (
                await client.put(
                    BASE + "/documents/report", headers=headers, json=body(1, "New evidence")
                )
            ).json()
        else:
            accepted = first
        receipt = await receipt_row(db, accepted["receipt"])
        async with db.connection() as conn, transaction(conn):
            if terminal == "expire":
                await execute(
                    conn, "update jobs set max_attempts=1 where id=:id", {"id": receipt["job_id"]}
                )
                job = present(
                    await jobs.claim(conn, "published-attempt", 60, kinds={"source.ingest"})
                )
                assert job.id == receipt["job_id"]
                await sources.set_status(conn, receipt["source_id"], "processing")
                await execute(
                    conn,
                    "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
                    {"id": job.id},
                )
                assert await jobs.requeue_expired(conn) == 1
            else:
                await jobs.cancel(conn, receipt["job_id"])
            detail = await ingestion.detail(conn, receipt["source_id"])
            assert detail["status"] == ("ready" if previous else "failed")
            assert detail["current_version"] == (1 if previous else None)
            assert detail["job"] is None
