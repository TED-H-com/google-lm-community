from typing import Any

from conftest import Sandbox

from glm.db.sql import execute, rows, transaction
from glm.jobs.worker import Worker
from glm.learn.settings import Policy, RunInput
from glm.store import learn


async def work(db: Sandbox, *, fail: bool = True) -> None:
    """Real worker ticks; advance this schema's queued delays rather than sleep."""
    db.registry.settings.lease_seconds = 60
    worker = Worker(db.registry)
    try:
        for _ in range(160):
            async with db.connection() as conn, transaction(conn):
                await execute(
                    conn,
                    "update jobs set run_after=systimestamp "
                    "where state='queued' and kind!='channel.notify'",
                )
            count = await worker.tick()
            await worker.drain()
            if not count:
                break
        else:
            raise AssertionError("Worker did not settle within 160 ticks")
        if fail:
            async with db.connection() as conn:
                failed = await rows(conn, "select kind,last_error from jobs where state='failed'")
            assert not failed, failed
    finally:
        worker.stop()
        await worker.drain()


async def run(
    db: Sandbox, policy: Policy | None = None, *, fail: bool = True, **options: Any
) -> dict[str, Any]:
    async with db.connection() as conn, transaction(conn):
        if policy:
            await learn.configure(conn, policy)
        await learn.request_run(conn, RunInput(**options))
    await work(db, fail=fail)
    async with db.connection() as conn:
        return (await learn.listing(conn, "runs"))["items"][0]
