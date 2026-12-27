import asyncio
import sys
from contextlib import suppress

import pytest
from conftest import Sandbox, present

from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.jobs.context import JobContext
from glm.jobs.worker import Worker
from glm.store import jobs


async def test_heartbeat_failure_waits_for_handler_before_retry(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(ctx: JobContext, payload: JsonObject) -> JsonObject:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
        return {}

    async def broken_heartbeat(ctx: JobContext) -> None:
        await started.wait()
        raise RuntimeError("heartbeat failed")

    original_fail = jobs.fail

    async def immediate_retry(conn, job, error, **kwargs):
        await original_fail(conn, job, error, backoff_seconds=0)

    monkeypatch.setattr(jobs, "fail", immediate_retry)
    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(conn, "test.heartbeat", max_attempts=2)
        job = present(await jobs.claim(conn, "first-worker", 60, kinds={"test.heartbeat"}))
        assert job.id == queued.id

    worker = Worker(db.registry)
    worker.settings.shutdown_grace_seconds = 10
    worker.handlers[job.kind] = handler
    monkeypatch.setattr(worker, "_heartbeat", broken_heartbeat)
    attempt = asyncio.create_task(worker._execute(db.slug, job))
    try:
        await asyncio.wait_for(cleaning.wait(), 10)
        async with db.connection() as conn, transaction(conn):
            assert present(await jobs.get(conn, job.id)).state == "running"
            assert await jobs.claim(conn, "second-worker", 60, kinds={job.kind}) is None
    finally:
        release.set()
        await asyncio.wait_for(attempt, 10)

    async with db.connection() as conn, transaction(conn):
        retry = present(await jobs.claim(conn, "second-worker", 60, kinds={job.kind}))
        assert retry.id == job.id and retry.attempts == 2


@pytest.mark.parametrize("stop_during_cleanup", [False, True])
async def test_heartbeat_failure_stops_worker_if_handler_ignores_cancellation(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, stop_during_cleanup: bool
) -> None:
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(ctx: JobContext, payload: JsonObject) -> JsonObject:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            while not release.is_set():
                with suppress(asyncio.CancelledError):
                    await release.wait()
        return {}

    async def broken_heartbeat(ctx: JobContext) -> None:
        await started.wait()
        raise RuntimeError("heartbeat failed")

    async with db.connection() as conn, transaction(conn):
        job = await jobs.enqueue(conn, "test.unresponsive", max_attempts=2)
    db.registry.settings.lease_seconds = 60
    db.registry.settings.worker_poll_seconds = 0.05
    db.registry.settings.shutdown_grace_seconds = 0.2
    worker = Worker(db.registry)
    worker.handlers.clear()
    worker.handlers[job.kind] = handler
    monkeypatch.setattr(worker, "_heartbeat", broken_heartbeat)
    running = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(cleaning.wait(), 10)
        if stop_during_cleanup:
            worker.stop()
        with pytest.raises(RuntimeError, match="handler.*did not stop"):
            await asyncio.wait_for(asyncio.shield(running), 2)
        async with db.connection() as conn, transaction(conn):
            assert present(await jobs.get(conn, job.id)).state == "running"
            assert await jobs.claim(conn, "second-worker", 60, kinds={job.kind}) is None
    finally:
        release.set()
        worker.stop()
        with suppress(Exception):
            await asyncio.wait_for(running, 10)


@pytest.mark.parametrize("entry", ["worker", "command"])
async def test_unresponsive_handler_exits_cli_process(db: Sandbox, entry: str) -> None:
    async with db.connection() as conn, transaction(conn):
        job = await jobs.enqueue(conn, "test.unresponsive-process", max_attempts=2)
        if entry == "worker":
            await jobs.enqueue(conn, "test.other-blocker")

    script = """
import asyncio
import sys
from pathlib import Path
from glm.cli import common, main
from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.jobs.worker import Worker
from glm.store import jobs

started = asyncio.Event()
other_started = asyncio.Event()

async def handler(ctx, payload):
    (other_started if ctx.job.kind == 'test.other-blocker' else started).set()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                pass

class BrokenWorker(Worker):
    def __init__(self, registry):
        super().__init__(registry)
        self.handlers.clear()
        self.handlers['test.unresponsive-process'] = handler
        self.handlers['test.other-blocker'] = handler

    async def _heartbeat(self, ctx):
        if ctx.job.kind == 'test.other-blocker':
            await asyncio.Event().wait()
        await started.wait()
        if sys.argv[2] == 'worker':
            await other_started.wait()
        raise RuntimeError('heartbeat failed')

settings = Settings(databases_file=Path(sys.argv[1]), lease_seconds=60,
                    worker_poll_seconds=0.05, shutdown_grace_seconds=0.2)
registry = lambda *_args: DatabaseRegistry(settings)
if sys.argv[2] == 'worker':
    main.DatabaseRegistry = registry
    main.Worker = BrokenWorker
    main.worker()
else:
    common.DatabaseRegistry = registry

    async def operation(reg):
        worker = BrokenWorker(reg)
        async with reg.connection('test') as conn, transaction(conn):
            job = await jobs.claim(conn, worker.id, 60, kinds={'test.unresponsive-process'})
        await worker._execute('test', job)

    common.run(operation)
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(db.path),
        entry,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), 20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 1
    assert b"handler did not stop" in stderr
    async with db.connection() as conn, transaction(conn):
        assert present(await jobs.get(conn, job.id)).state == "running"
        assert await jobs.claim(conn, "second-worker", 60, kinds={job.kind}) is None
