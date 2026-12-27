import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from conftest import Sandbox, present

from glm.db.sql import Connection, execute, transaction
from glm.dto import JsonObject, ScheduleSpec, now
from glm.jobs import scheduler
from glm.jobs.context import JobContext
from glm.jobs.errors import JobInputError
from glm.jobs.registry import job_handler
from glm.jobs.worker import Worker
from glm.store import jobs, schedules


async def test_queue_lifecycle(conn: Connection) -> None:
    first = await jobs.enqueue(conn, "noop", {"a": 1}, dedupe_key="same")
    assert (await jobs.enqueue(conn, "noop", dedupe_key="same")).id == first.id
    future = await jobs.enqueue(conn, "noop", run_after=now() + timedelta(days=1), priority=100)
    high = await jobs.enqueue(conn, "noop", priority=10, max_attempts=2)
    claim = await jobs.claim(conn, "worker")
    assert claim and claim.id == high.id and claim.attempts == 1
    await jobs.heartbeat(conn, claim, progress={"percent": 50})
    assert present(await jobs.get(conn, claim.id)).progress == {"percent": 50}
    await jobs.fail(conn, claim, "temporary")
    waiting = await jobs.get(conn, claim.id)
    assert waiting is not None
    assert waiting.state == "queued" and waiting.run_after > now()
    claimed_first = await jobs.claim(conn, "worker")
    assert claimed_first and claimed_first.id == first.id
    await jobs.complete(conn, claimed_first, {"done": True})
    assert present(await jobs.get(conn, first.id)).state == "succeeded"
    assert (await jobs.enqueue(conn, "noop", dedupe_key="same")).id != first.id
    await execute(conn, "update jobs set run_after=systimestamp where id=:id", {"id": high.id})
    retry = await jobs.claim(conn, "worker")
    assert retry and retry.id == high.id and retry.attempts == 2
    await jobs.fail(conn, retry, "permanent", backoff_seconds=0)
    assert present(await jobs.get(conn, high.id)).state == "failed"
    assert (await jobs.cancel(conn, future.id)).state == "cancelled"
    page = await jobs.list_jobs(conn, limit=2)
    assert len(page.items) == 2 and page.next_cursor
    assert (await jobs.list_jobs(conn, cursor=page.next_cursor)).items
    assert len((await jobs.list_jobs(conn, state="failed")).items) == 1


async def test_claim_concurrent_and_expiry(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        ids = {(await jobs.enqueue(conn, "noop")).id for _ in range(8)}

    async def consumer(worker_id: str):
        result = []
        while True:
            async with db.connection() as conn, transaction(conn):
                job = await jobs.claim(conn, worker_id)
                if job is None:
                    break
                result.append(job)
        return result

    left, right = await asyncio.gather(consumer("a"), consumer("b"))
    assert {j.id for j in left}.isdisjoint({j.id for j in right})
    assert {j.id for j in [*left, *right]} == ids
    stale = (left + right)[0]
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
            {"id": stale.id},
        )
        assert await jobs.requeue_expired(conn) == 1
        reclaimed = await jobs.claim(conn, "c")
        assert reclaimed and reclaimed.id == stale.id and reclaimed.attempts == 2
        with pytest.raises(jobs.LeaseLost):
            await jobs.complete(conn, stale)
        await jobs.cancel(conn, reclaimed.id)
        with pytest.raises(jobs.LeaseLost):
            await jobs.heartbeat(conn, reclaimed)
        with pytest.raises(jobs.LeaseLost):
            await jobs.complete(conn, reclaimed)
        exhausted = await jobs.enqueue(conn, "noop", max_attempts=1)
        attempted = await jobs.claim(conn, "last")
        assert attempted and attempted.id == exhausted.id
        await execute(
            conn,
            "update jobs set lease_until=systimestamp-interval '1' second where id=:id",
            {"id": exhausted.id},
        )
        await jobs.requeue_expired(conn)
        assert present(await jobs.get(conn, exhausted.id)).state == "failed"


async def test_concurrent_dedupe(db: Sandbox) -> None:
    async def enqueue():
        async with db.connection() as conn, transaction(conn):
            return await jobs.enqueue(conn, "noop", dedupe_key="concurrent")

    result = await asyncio.gather(*(enqueue() for _ in range(4)))
    assert len({job.id for job in result}) == 1


async def test_scheduler(conn: Connection) -> None:
    spec = ScheduleSpec(interval_seconds=60)
    schedule = await schedules.upsert(
        conn, "test schedule", "noop", spec, next_run_at=now() - timedelta(seconds=1)
    )
    assert await scheduler.tick(conn) == 1
    current = next(s for s in await schedules.list_schedules(conn) if s.id == schedule.id)
    assert current.last_job_id and current.last_run_at and current.next_run_at > now()
    again = await schedules.upsert(
        conn, "test schedule", "noop", spec, next_run_at=now() - timedelta(seconds=1)
    )
    assert again.id == schedule.id
    assert await scheduler.tick(conn) == 1
    assert len((await jobs.list_jobs(conn)).items) == 1
    assert not await schedules.list_due(conn)
    daily = ScheduleSpec(daily_at="02:30", timezone="America/New_York")
    assert schedules.next_run(daily, datetime(2026, 3, 8, 6, tzinfo=UTC)) == datetime(
        2026, 3, 8, 7, 30, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        schedules.next_run(ScheduleSpec(), now())


async def test_worker_noop_and_keepalive(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        job = await jobs.enqueue(conn, "noop", {"text": "你好"})
        await schedules.upsert(
            conn,
            "keepalive",
            "keepalive",
            ScheduleSpec(daily_at="03:00"),
            next_run_at=now() - timedelta(seconds=1),
        )
    worker = Worker(db.registry)
    assert await worker.tick() == 2
    await worker.drain()
    async with db.connection() as conn:
        done = await jobs.get(conn, job.id)
        assert done and done.state == "succeeded" and done.result == {"echo": {"text": "你好"}}
        assert len((await jobs.list_jobs(conn, state="succeeded")).items) == 2


@job_handler("test_wait")
async def wait_handler(ctx: JobContext, payload: JsonObject) -> JsonObject:
    await asyncio.sleep(20)
    return {}


@job_handler("test_error")
async def error_handler(ctx: JobContext, payload: JsonObject) -> JsonObject:
    raise JobInputError("deliberate handler failure")


async def test_worker_shutdown_and_failure(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        slow = await jobs.enqueue(conn, "test_wait")
        failed = await jobs.enqueue(conn, "test_error", max_attempts=1)
    worker = Worker(db.registry)
    worker.settings.shutdown_grace_seconds = 0.1
    assert await worker.tick() == 2
    await asyncio.sleep(0.1)
    await worker.drain()
    async with db.connection() as conn:
        released = await jobs.get(conn, slow.id)
        assert released and released.state == "queued" and released.attempts == 0
        error = await jobs.get(conn, failed.id)
        assert error and error.state == "failed" and "deliberate" in (error.last_error or "")


async def test_worker_limits_heartbeat_and_cancel(db: Sandbox) -> None:
    db.registry.settings.worker_concurrency = 1
    db.registry.settings.notebook_concurrency = 1
    async with db.connection() as conn, transaction(conn):
        slow = await jobs.enqueue(conn, "test_wait")
        queued = await jobs.enqueue(conn, "noop")
    worker = Worker(db.registry)
    assert await worker.tick() == 1
    assert await worker.tick() == 0
    assert worker._idle_delay["test"] == worker.settings.worker_poll_seconds
    async with db.connection() as conn:
        initial = present(await jobs.get(conn, slow.id))
        assert present(await jobs.get(conn, queued.id)).state == "queued"
    await asyncio.sleep(1.2)
    async with db.connection() as conn, transaction(conn):
        updated = present(await jobs.get(conn, slow.id))
        assert updated.lease_until and initial.lease_until
        assert updated.lease_until > initial.lease_until
        await jobs.cancel(conn, slow.id)
    # The heartbeat observes cancellation and cancels the handler without reviving the job.
    await asyncio.wait_for(worker.drain(), 3)
    async with db.connection() as conn:
        assert present(await jobs.get(conn, slow.id)).state == "cancelled"
    assert await worker.tick() == 1
    await worker.drain()
