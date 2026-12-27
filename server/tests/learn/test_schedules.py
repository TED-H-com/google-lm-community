import asyncio
from datetime import timedelta
from typing import Literal

import pytest
from learn_support import Sandbox

from glm.db.sql import Connection, execute, transaction
from glm.dto import new_id, now
from glm.jobs import scheduler
from glm.jobs.worker import Worker
from glm.learn.settings import Policy, WatchInput
from glm.store import jobs, learn, schedules


@pytest.mark.parametrize("action", ["add", "update", "delete", "configure"])
async def test_reconciliation_keeps_overdue_occurrence_until_dispatch(
    conn: Connection, action: Literal["add", "update", "delete", "configure"]
) -> None:
    policy = Policy()
    await learn.configure(conn, policy)
    watch = await learn.add_watch(conn, WatchInput(kind="sources"))
    overdue = now() - timedelta(hours=1)
    await execute(
        conn,
        "update schedules set next_run_at=:at where name='learn.daily'",
        {"at": overdue},
    )

    if action == "add":
        await learn.add_watch(conn, WatchInput(kind="sources"))
    elif action == "update":
        await learn.update_watch(conn, watch["id"], WatchInput(kind="sources", title="Changed"))
    elif action == "delete":
        await learn.remove_watch(conn, watch["id"])
    else:
        await learn.configure(conn, policy)

    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at == overdue
    assert await scheduler.tick(conn) == 1
    dispatched = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert dispatched.last_job_id is not None
    job = await jobs.get(conn, dispatched.last_job_id)
    assert job is not None and job.kind == "learn.run" and job.payload == {"scheduled": True}
    assert dispatched.next_run_at > now()
    await learn.sync_schedule(conn)
    reconciled = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert reconciled.next_run_at > now()


async def test_schedule_policy_changes_recalculate_future_occurrence(conn: Connection) -> None:
    policy = Policy(daily_at="07:00", timezone="UTC")
    await learn.configure(conn, policy)
    await execute(
        conn,
        "update schedules set next_run_at=:at where name='learn.daily'",
        {"at": now() + timedelta(days=3)},
    )
    changed = policy.model_copy(update={"daily_at": "09:00"})
    await learn.configure(conn, changed)
    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.spec.daily_at == "09:00"
    assert now() < schedule.next_run_at < now() + timedelta(days=1, minutes=1)

    await learn.configure(conn, changed.model_copy(update={"enabled": False}))
    await execute(
        conn,
        "update schedules set next_run_at=:at where name='learn.daily'",
        {"at": now() - timedelta(hours=1)},
    )
    await learn.configure(conn, changed)
    resumed = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert resumed.enabled and resumed.next_run_at > now()


async def test_reconciliation_does_not_restore_concurrently_dispatched_occurrence(
    db: Sandbox,
) -> None:
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, Policy())
        await execute(
            conn,
            "update schedules set next_run_at=:at where name='learn.daily'",
            {"at": now() - timedelta(hours=1)},
        )

    async def add_watch() -> None:
        async with db.connection() as conn, transaction(conn):
            await learn.add_watch(conn, WatchInput(kind="sources"))

    task: asyncio.Task[None] | None = None
    try:
        async with db.connection() as conn, transaction(conn):
            assert await scheduler.tick(conn) == 1
            task = asyncio.create_task(add_watch())
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        await asyncio.wait_for(task, timeout=10)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with db.connection() as conn:
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.last_job_id is not None and schedule.next_run_at > now()


@pytest.mark.parametrize("error", [None, "temporary failure"])
async def test_unchecked_subdaily_watch_is_scheduled_and_advances_after_check(
    conn: Connection, error: str | None
) -> None:
    daily_at = (now() + timedelta(hours=12)).strftime("%H:%M")
    await learn.configure(conn, Policy(daily_at=daily_at))
    watch = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
    assert watch["last_checked_at"] is None

    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at <= now()
    assert await scheduler.tick(conn) == 1
    await learn.checked_watch(conn, watch, error)

    checked = await learn.get(conn, "watches", watch["id"])
    assert checked["last_checked_at"] is not None
    assert checked["last_error"] == error
    assert checked["failures"] == (1 if error else 0)
    assert checked["next_check_at"] - checked["last_checked_at"] > timedelta(minutes=59)
    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at == checked["next_check_at"]
    assert await scheduler.tick(conn) == 0


async def test_unchecked_watch_waits_while_watch_processing_is_disabled(conn: Connection) -> None:
    daily_at = (now() + timedelta(hours=12)).strftime("%H:%M")
    policy = Policy(daily_at=daily_at, watches=False)
    await learn.configure(conn, policy)
    await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at > now() + timedelta(hours=1)

    await learn.configure(conn, policy.model_copy(update={"watches": True}))
    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at <= now()


async def test_failed_run_reschedules_unchecked_watch_until_paused(conn: Connection) -> None:
    daily_at = (now() + timedelta(hours=12)).strftime("%H:%M")
    await learn.configure(conn, Policy(daily_at=daily_at))
    watch = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))

    for failures in range(1, 4):
        assert await scheduler.tick(conn) == 1
        job = await jobs.claim(conn, "failed-watch", 300, kinds=["learn.run"])
        assert job is not None
        run = await learn.start_run(conn, job)
        assert run is not None
        await jobs.complete(conn, job, {})
        await learn.fail_run(conn, run["id"], "collect: RuntimeError: down")

        assert (await learn.get(conn, "watches", watch["id"]))["last_checked_at"] is None
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.enabled is (failures < 3)
        if failures < 3:
            assert schedule.next_run_at <= now()


@pytest.mark.parametrize("skipped", ["watches", "collect"])
async def test_budget_deferral_keeps_an_earlier_daily_run(
    conn: Connection, monkeypatch: pytest.MonkeyPatch, skipped: str
) -> None:
    current = now().replace(hour=10, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(learn, "now", lambda: current)
    monkeypatch.setattr(schedules, "now", lambda: current)
    policy = Policy(daily_at="12:00", timezone="UTC")
    await learn.configure(conn, policy)
    watch = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
    daily = current.replace(hour=12)
    await execute(
        conn, "update schedules set next_run_at=:at where name='learn.daily'", {"at": daily}
    )
    await execute(
        conn,
        """insert into learn_runs(id,request_job_id,state,policy,options,report,finished_at)
        values(:id,:job,'budget',:policy,:options,:report,:finished)""",
        {
            "id": new_id(),
            "job": new_id(),
            "policy": policy.model_dump(),
            "options": {},
            "report": {"budget": "pages_fetched", "skipped": [skipped]},
            "finished": current,
        },
    )

    await learn.checked_watch(conn, watch)
    schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
    assert schedule.next_run_at == (daily if skipped == "watches" else current + timedelta(hours=1))


async def test_unchecked_watch_waits_for_budget_reset_after_budget_stop(db: Sandbox) -> None:
    daily_at = (now() + timedelta(hours=12)).strftime("%H:%M")
    policy = Policy(
        daily_at=daily_at,
        pages_fetched=0,
        gaps=False,
        guides=False,
        overview=False,
        quality=False,
        digest=False,
        notifications=False,
    )
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, policy)
        watch = await learn.add_watch(
            conn, WatchInput(kind="feed", target="http://127.0.0.1:1/feed", interval_hours=1)
        )
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.next_run_at <= now()

    db.registry.settings.lease_seconds = 60
    worker = Worker(db.registry)
    try:
        for _ in range(40):
            await worker.tick()
            await worker.drain()
            async with db.connection() as conn:
                runs = (await learn.listing(conn, "runs"))["items"]
            if runs and runs[0]["state"] == "budget":
                break
        else:
            raise AssertionError("Learning run did not reach its budget stop")
    finally:
        worker.stop()
        await worker.drain()

    assert runs[0]["report"]["budget"] == "pages_fetched"
    async with db.connection() as conn, transaction(conn):
        checked = await learn.get(conn, "watches", watch["id"])
        assert checked["last_checked_at"] is None
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.next_run_at > now()
        midnight = (now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        assert schedule.next_run_at <= midnight
        assert await scheduler.tick(conn) == 0

        # Every reconciliation must retain the deferral, including watch edits and policy changes.
        deferred = schedule.next_run_at
        await learn.sync_schedule(conn)
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.next_run_at == deferred
        other = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
        await learn.update_watch(conn, other["id"], WatchInput(kind="sources", interval_hours=1))
        await learn.remove_watch(conn, other["id"])
        await learn.configure(conn, policy)
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.next_run_at == deferred

        # A budget stop from the previous UTC day no longer defers the watch.
        await execute(
            conn,
            "update learn_runs set finished_at=:finished where id=:id",
            {"finished": midnight - timedelta(days=2), "id": runs[0]["id"]},
        )
        await learn.sync_schedule(conn)
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "learn.daily")
        assert schedule.next_run_at <= now()
