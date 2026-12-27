"""Bounded worker across all ready notebook databases; no transaction spans handler work."""

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from contextlib import suppress

from glm.archive.fence import operation
from glm.asyncio_tools import protected
from glm.cloud.monitor import Autostart
from glm.db import events
from glm.db.registry import DatabaseRegistry
from glm.db.sql import session_limit, transaction
from glm.dto import Job
from glm.jobs import scheduler
from glm.jobs.context import JobContext
from glm.jobs.errors import public_failure
from glm.jobs.registry import discover
from glm.store import jobs, ops, vectors

logger = logging.getLogger(__name__)


class HandlerDidNotStop(RuntimeError):
    """The worker must exit rather than retry beside an active handler."""


class Worker:
    def __init__(self, registry: DatabaseRegistry) -> None:
        self.registry = registry
        self.settings = registry.settings
        self.id = f"worker-{uuid.uuid4().hex}"
        self.handlers = discover()
        self._cloud_autostart = Autostart(registry)
        self.stop_event = asyncio.Event()
        self.tasks: dict[str, set[asyncio.Task[None]]] = defaultdict(set)
        self._rotation = 0
        self._ops_heartbeat: dict[str, float] = defaultdict(float)
        self._slots = asyncio.Semaphore(self.settings.worker_concurrency)
        self._polls: dict[str, asyncio.Task[int]] = {}
        self._next_poll: dict[str, float] = defaultdict(float)
        self._idle_delay: dict[str, float] = defaultdict(lambda: self.settings.worker_poll_seconds)
        self._wake_generation: dict[str, int] = defaultdict(int)
        self._wake_event = asyncio.Event()
        self._databases: dict[events.DatabaseKey, list[str]] = {}
        self._fatal_error: HandlerDidNotStop | None = None
        self._fatal_job_id: str | None = None
        self._fatal_event = asyncio.Event()
        events.subscribe(self._on_event)

    def wake(self, slug: str) -> None:
        self._next_poll[slug] = 0
        self._idle_delay[slug] = self.settings.worker_poll_seconds
        self._wake_generation[slug] += 1
        self._wake_event.set()

    def _on_event(self, event: events.Event, database: events.DatabaseKey) -> None:
        if event in {"jobs", "schema"}:
            for slug in self._databases.get(database, []):
                self.wake(slug)

    def stop(self) -> None:
        self.stop_event.set()
        self._wake_event.set()

    async def _heartbeat(self, ctx: JobContext) -> None:
        while True:
            await asyncio.sleep(self.settings.lease_seconds / 3)
            async with ctx.connection() as conn, transaction(conn):
                await jobs.heartbeat(conn, ctx.job, self.settings.lease_seconds)

    async def _cancel_after_heartbeat_failure(self, task: asyncio.Task, job: Job) -> None:
        if task.done():
            return
        task.cancel()
        done, _ = await asyncio.wait([task], timeout=self.settings.shutdown_grace_seconds)
        if not done:

            def consume(completed: asyncio.Task) -> None:
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(consume)
            self._fatal_error = HandlerDidNotStop(
                f"Job {job.id} handler did not stop after heartbeat failure / "
                "心跳失敗後工作處理程序未能停止"
            )
            self._fatal_job_id = job.id
            self._fatal_event.set()
            self.stop()
            raise self._fatal_error

    async def _execute(self, slug: str, job: Job) -> None:
        ctx = JobContext(self.registry, slug, job)
        handler_task: asyncio.Task | None = None
        heartbeat_task: asyncio.Task | None = None
        try:
            handler = self.handlers[job.kind]
            handler_task = asyncio.create_task(handler(ctx, job.payload))
            heartbeat_task = asyncio.create_task(self._heartbeat(ctx))
            done, _ = await asyncio.wait(
                [handler_task, heartbeat_task], return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat_task in done:
                try:
                    heartbeat_task.result()  # A lost lease cancels the handler below.
                except jobs.LeaseLost:
                    raise
                except Exception:
                    await protected(self._cancel_after_heartbeat_failure(handler_task, job))
                    raise
            result = await handler_task
            async with ctx.connection() as conn, transaction(conn):
                await jobs.complete(conn, job, result)
        except jobs.LeaseLost:
            logger.info("Job %s no longer owns its lease", job.id)
        except HandlerDidNotStop:
            handler_task = None
            raise
        except asyncio.CancelledError:
            if self._fatal_error and self._fatal_job_id == job.id:
                handler_task = None
                raise self._fatal_error from None
            # Cancel handler first, then release; otherwise another worker could overlap it.
            if handler_task:
                handler_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await handler_task
            async with ctx.connection() as conn, transaction(conn):
                await jobs.release(conn, job)
            raise
        except Exception as exc:
            logger.exception("Job %s failed", job.id)
            heartbeat_failed = (
                heartbeat_task is not None
                and heartbeat_task.done()
                and not heartbeat_task.cancelled()
                and heartbeat_task.exception() is exc
            )
            detail = public_failure(
                exc, "Worker heartbeat connection lost" if heartbeat_failed else "Job failed"
            )
            capacity = session_limit(exc)
            if capacity:
                for task in (handler_task, heartbeat_task):
                    if task and not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await task
            deadline = time.monotonic() + self.settings.lease_seconds
            while True:
                remaining = deadline - time.monotonic()
                try:
                    async with asyncio.timeout(max(0.0, remaining) if capacity else None):
                        async with ctx.connection() as conn, transaction(conn):
                            if capacity:
                                await jobs.retry_session_limit(conn, job)
                            else:
                                await jobs.fail(conn, job, detail)
                    break
                except jobs.LeaseLost:
                    break
                except Exception as recording_error:
                    remaining = deadline - time.monotonic()
                    if (
                        capacity
                        and (
                            session_limit(recording_error)
                            or isinstance(recording_error, TimeoutError)
                        )
                        and remaining > 0
                    ):
                        await asyncio.sleep(min(1.0, remaining))
                        continue
                    logger.exception(
                        "Could not record failure; lease recovery will handle %s", job.id
                    )
                    break
        finally:
            for task in (handler_task, heartbeat_task):
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task

    async def _poll_notebook(self, slug: str, clock: float | None) -> int:
        with operation():
            return await self._poll_operation(slug, clock)

    async def _poll_operation(self, slug: str, clock: float | None) -> int:
        generation = self._wake_generation[slug]
        started = 0
        activity = False
        try:
            if (await self.registry.probe(slug)).state != "ready":
                if not await self._cloud_autostart.maybe_start(slug):
                    return 0
                if (await self.registry.probe(slug, force=True)).state != "ready":
                    return 0
            if time.monotonic() >= self._ops_heartbeat[slug]:
                self._ops_heartbeat[slug] = time.monotonic() + 60
                try:
                    async with self.registry.connection(slug) as conn, transaction(conn):
                        await ops.heartbeat(conn, self.id)
                except Exception:
                    logger.warning("Notebook %s worker heartbeat failed", slug, exc_info=True)
            async with self.registry.connection(slug) as conn, transaction(conn):
                await self._cloud_autostart.observe(slug, conn)
                state = await jobs.poll_state(conn, self.handlers.keys())
                if not any(state.values()):
                    return 0
                # Visible work keeps fast polling even while all execution slots are busy.
                activity = state["queued"] or state["expired"]
                if state["expired"]:
                    await jobs.requeue_expired(conn)
                if state["scheduled"]:
                    activity = bool(await scheduler.tick(conn)) or activity
                # Finish maintenance before handlers start. Read-only polls never commit.
                if conn.transaction_in_progress:
                    await conn.commit()
                if state["reembed_cleanup"] or state["expired"]:
                    for set_id in await vectors.terminal_reembed_targets(conn):
                        activity = (
                            await vectors.drop_terminal_reembed_target(conn, set_id) or activity
                        )
                while (
                    not self.stop_event.is_set()
                    and len(self.tasks[slug]) < self.settings.notebook_concurrency
                    and not self._slots.locked()
                ):
                    await self._slots.acquire()
                    assigned = False
                    try:
                        job = await jobs.claim(
                            conn, self.id, self.settings.lease_seconds, kinds=self.handlers.keys()
                        )
                        if job is None:
                            break
                        await conn.commit()
                        task = asyncio.create_task(self._execute(slug, job))
                        self.tasks[slug].add(task)

                        def finished(task: asyncio.Task[None], slug: str = slug) -> None:
                            self.tasks[slug].discard(task)
                            self._slots.release()
                            self.wake(slug)
                            if self._fatal_error and not task.cancelled():
                                task.exception()

                        task.add_done_callback(finished)
                        assigned = True
                        started += 1
                    finally:
                        if not assigned:
                            self._slots.release()
        except Exception:
            logger.exception("Notebook %s worker poll failed", slug)
        finally:
            delay = self.settings.worker_poll_seconds
            if not started and not activity:
                delay = min(self.settings.worker_idle_seconds, self._idle_delay[slug] * 2)
            if generation == self._wake_generation[slug]:
                self._idle_delay[slug] = delay
                self._next_poll[slug] = (time.monotonic() if clock is None else clock) + delay
        return started

    async def _start_polls(
        self, respect_backoff: bool, clock: float | None
    ) -> list[asyncio.Task[int]]:
        entries = await self.registry.entries()
        self._databases = {}
        for slug, config in entries.items():
            self._databases.setdefault((config.dsn, config.user.upper()), []).append(slug)
        slugs = list(entries)
        if slugs:
            offset = self._rotation % len(slugs)
            self._rotation += 1
            slugs = slugs[offset:] + slugs[:offset]
        current = time.monotonic() if clock is None else clock
        for slug in slugs:
            if self.stop_event.is_set():
                break
            existing = self._polls.get(slug)
            if existing is not None and not existing.done():
                continue
            if respect_backoff and self._next_poll[slug] > current:
                continue
            self._polls[slug] = asyncio.create_task(self._poll_notebook(slug, clock))
        return list(self._polls.values())

    async def tick(self, *, respect_backoff: bool = False, now: float | None = None) -> int:
        """Deterministic poll: force due work by default; inject a clock to test backoff.

        The long-lived run loop launches per-notebook polls without waiting for other
        databases' network operations. tick awaits this poll round for tests/operators.
        """
        tasks = await self._start_polls(respect_backoff, now)
        results = await asyncio.gather(*tasks)
        for slug, task in list(self._polls.items()):
            if task.done():
                self._polls.pop(slug)
        return sum(results)

    async def drain(self) -> None:
        """Finish active handlers within the configured grace, then release cancelled attempts."""
        if self._fatal_error:
            raise self._fatal_error
        tasks = [task for tasks in self.tasks.values() for task in tasks]
        if tasks:
            group = asyncio.gather(*tasks, return_exceptions=True)
            fatal = asyncio.create_task(self._fatal_event.wait())
            try:
                done, _ = await asyncio.wait(
                    [group, fatal],
                    timeout=self.settings.shutdown_grace_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if self._fatal_error:
                    raise self._fatal_error
                if group not in done:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.wait([group, fatal], return_when=asyncio.FIRST_COMPLETED)
                if self._fatal_error:
                    raise self._fatal_error
                await group
            except asyncio.CancelledError:
                group.cancel()
                raise
            finally:
                fatal.cancel()
        if self._fatal_error:
            raise self._fatal_error

    async def run(self) -> None:
        try:
            while not self.stop_event.is_set():
                self._wake_event.clear()
                # Do not await slow probes/polls here: healthy databases get their next
                # poll even if another notebook is still connecting over TLS.
                await self._start_polls(True, None)
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake_event.wait(), self.settings.worker_poll_seconds
                    )
        finally:
            for task in self._polls.values():
                task.cancel()
            await asyncio.gather(*self._polls.values(), return_exceptions=True)
            self._polls.clear()
            await self.drain()
