"""Owned async work: isolate cleanup from repeated caller cancellation and join it."""

import asyncio
import enum
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Coroutine, Iterable
from contextlib import suppress
from typing import Any

import anyio

logger = logging.getLogger(__name__)
CLEANUP_GRACE_SECONDS = 2.0


class Signal(enum.Enum):
    """What StreamPump.poll returns when it has no value to hand over."""

    IDLE = enum.auto()  # Nothing arrived within the wait; the source is still running.
    END = enum.auto()  # The source finished.


IDLE, END = Signal.IDLE, Signal.END


async def protected[T](work: Awaitable[T]) -> T:
    """Finish bounded cleanup despite AnyIO scopes or repeated plain Task.cancel().

    The operation must supply its own deadline. Shielding the await (not merely
    the cancel scope) prevents a cancelled caller from cancelling the child again.
    Caller cancellation is re-raised only after the owned operation has settled.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    cancelled = True
            except BaseException:
                break
    if cancelled:
        # Retrieve an exception too, so an abandoned cleanup never logs an unhandled task.
        with suppress(BaseException):
            task.result()
        raise asyncio.CancelledError
    return task.result()


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        with suppress(BaseException):
            task.exception()


def _log_task_failure(task: asyncio.Task[Any], primary: BaseException | None = None) -> None:
    if not task.cancelled() and (error := task.exception()) is not None and error is not primary:
        logger.warning("Diagnostic check failed", exc_info=error)


def _log_abandoned_stream(task: asyncio.Task[Any]) -> None:
    """Take a stream task's exception once it ends, and log that cleanup gave up."""
    if task.cancelled():
        logger.warning("Stream source cleanup timed out")
        return
    exc = task.exception()
    if exc is None:
        logger.warning("Stream source cleanup timed out")
    else:
        logger.warning("Stream source cleanup timed out: %s", exc)


async def cancel_tasks[T](
    tasks: Iterable[asyncio.Task[T]],
    *,
    slugs: Iterable[str] | None = None,
    grace_seconds: float | None = None,
    log_failures: bool = False,
) -> set[asyncio.Task[T]]:
    """Cancel unfinished tasks, wait up to `grace_seconds` inside `protected()`,
    retrieve exceptions from finished tasks, and return any tasks still running.

    Diagnostic callers run this in finally and log every unexpected failure except
    the exception already propagating to their caller.
    """
    primary = sys.exception() if log_failures else None
    task_list = list(tasks)
    slug_map = dict(zip(task_list, slugs, strict=True)) if slugs is not None else {}
    pending = [t for t in task_list if not t.done()]
    for t in pending:
        t.cancel()
    bound = CLEANUP_GRACE_SECONDS if grace_seconds is None else grace_seconds

    async def _wait() -> None:
        await asyncio.wait(pending, timeout=max(0.0, bound))

    still_running: set[asyncio.Task[T]] = set()
    try:
        if pending:
            await protected(_wait())
    finally:
        for t in task_list:
            if t.done():
                if log_failures:
                    _log_task_failure(t, primary)
                else:
                    _consume_task_exception(t)
            else:
                still_running.add(t)
                # Do not retain the primary traceback while a straggler runs.
                t.add_done_callback(_log_task_failure if log_failures else _consume_task_exception)
                if t in slug_map:
                    logger.warning("Notebook task cleanup timed out: %s", slug_map[t])
                else:
                    logger.warning("Task cleanup timed out")
    return still_running


async def run_checks(checks: Iterable[Coroutine[Any, Any, None]]) -> None:
    """Preserve the first unexpected error and join the other checks on exit.

    Checks report expected failures themselves. Shield each task so cancellation
    reaches it once, through cancel_tasks, even when the caller is cancelled again.
    """
    tasks = [asyncio.create_task(check) for check in checks]
    try:
        await asyncio.gather(*(asyncio.shield(task) for task in tasks))
    finally:
        await cancel_tasks(tasks, log_failures=True)


class StreamPump[T]:
    """Run an iterator in one stable task, with backpressure and exactly one aclose.

    Async-generator timeout and cancel scopes must not move between tasks on each
    anext(). This also gives the reader one task to stop and join on disconnect.
    """

    def __init__(self, source: AsyncIterator[T], cleanup_seconds: float = 5) -> None:
        self.source = source
        self.cleanup_seconds = cleanup_seconds
        self._ready = asyncio.Event()
        self._space = asyncio.Event()
        self._space.set()
        self._value: T
        self._observed = False
        self.task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        try:
            async for value in self.source:
                await self._space.wait()
                self._space.clear()
                self._value = value
                self._ready.set()
        finally:
            close = getattr(self.source, "aclose", None)
            if close:
                await close()

    async def __aenter__(self) -> "StreamPump[T]":
        self.task = asyncio.create_task(self._run(), name="glm-stream")
        # Completion also wakes the reader on cancellation or a failed aclose.
        self.task.add_done_callback(lambda _: self._ready.set())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if not self._observed:
            await protected(self._stop())

    async def _stop(self) -> None:
        assert self.task is not None
        if not self.task.done():
            self.task.cancel()
        # Only the owned deadline may interrupt an unresponsive cleanup. Caller
        # cancellations cannot reach it. Normal DB/provider cleanup is bounded below this.
        done, _ = await asyncio.wait([self.task], timeout=self.cleanup_seconds)
        if not done:
            self.task.cancel()
            done, _ = await asyncio.wait([self.task], timeout=self.cleanup_seconds)
        if not done:
            self.task.add_done_callback(_log_abandoned_stream)
            return
        with suppress(asyncio.CancelledError):
            await self.task

    def __aiter__(self) -> "StreamPump[T]":
        return self

    def _take(self) -> T:
        # A completed producer can still have one unread value. Its task owns
        # the terminal result, including errors raised while closing the source.
        if self._space.is_set():
            assert self.task is not None
            self._observed = True
            self.task.result()
            raise StopAsyncIteration
        value = self._value
        del self._value
        self._ready.clear()
        self._space.set()
        if self.task is not None and self.task.done():
            self._ready.set()
        return value

    async def __anext__(self) -> T:
        await self._ready.wait()
        return self._take()

    async def poll(self, seconds: float) -> T | Signal:
        """Time only the wait. A provider's own TimeoutError must reach the reader."""
        try:
            await asyncio.wait_for(self._ready.wait(), seconds)
        except TimeoutError:
            return IDLE
        try:
            return self._take()
        except StopAsyncIteration:
            return END
