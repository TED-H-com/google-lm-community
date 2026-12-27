"""StreamPump.poll: a wait that ran out is not an error, and a source error is not a wait."""

import asyncio
import logging
from typing import cast

import pytest
from fastapi import Request

from glm.api.sse import Event, stream
from glm.asyncio_tools import END, IDLE, StreamPump, protected


async def test_poll_separates_idle_from_source_errors() -> None:
    async def source():
        yield 1
        await asyncio.sleep(0.3)
        yield 2
        raise TimeoutError("from the source")

    async with StreamPump(source()) as pump:
        assert await pump.poll(2) == 1
        assert await pump.poll(0.01) is IDLE  # Nothing yet; the pending value is not lost.
        assert await pump.poll(2) == 2
        with pytest.raises(TimeoutError, match="from the source"):
            await pump.poll(2)

    async def short():
        yield 1

    async with StreamPump(short()) as pump:
        assert await pump.poll(2) == 1
        assert await pump.poll(2) is END


async def test_sse_ends_when_the_iterator_raises_timeout() -> None:
    """A TimeoutError from the event source ends the response; it is not a quiet period."""

    class Connected:
        async def is_disconnected(self) -> bool:
            return False

    async def events():
        yield Event("job.progress", {"done": 0})
        raise TimeoutError("database did not answer")

    response = stream(cast(Request, Connected()), events(), 0.05)
    frames = []
    with pytest.raises(TimeoutError, match="database did not answer"):
        async with asyncio.timeout(3):
            async for frame in response.body_iterator:
                frames.append(frame)
    assert frames == [Event("job.progress", {"done": 0}).encode()]


async def test_protected_waits_for_cleanup_through_repeated_cancellation() -> None:
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        started.set()
        await release.wait()
        finished.set()

    async with asyncio.timeout(3):
        owner = asyncio.create_task(protected(cleanup()))
        await started.wait()
        for _ in range(2):
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert finished.is_set()


async def test_stream_preserves_payloads_and_error_identity() -> None:
    failure = TimeoutError("provider")

    async def source():
        yield None
        yield failure
        raise failure

    async with asyncio.timeout(3), StreamPump(source()) as pump:
        assert await anext(pump) is None
        assert await pump.poll(1) is failure
        with pytest.raises(TimeoutError) as raised:
            await anext(pump)
        assert raised.value is failure


async def test_disconnect_joins_backpressured_producer_in_its_own_task() -> None:
    closed: list[asyncio.Task[object] | None] = []
    produced: list[int] = []
    blocked = asyncio.Event()

    async def source():
        try:
            for value in range(10):
                produced.append(value)
                if value == 2:
                    blocked.set()
                yield value
        finally:
            closed.append(asyncio.current_task())

    async with asyncio.timeout(3):
        async with StreamPump(source()) as pump:
            assert await anext(pump) == 0
            await blocked.wait()
            assert produced == [0, 1, 2]
        assert closed == [pump.task]
        assert pump.task is not None and pump.task.done()


@pytest.mark.parametrize("poll", [True, False])
async def test_reader_observes_close_failure_after_last_value(poll: bool) -> None:
    class BrokenClose:
        remaining = True

        def __aiter__(self) -> "BrokenClose":
            return self

        async def __anext__(self) -> int:
            if not self.remaining:
                raise StopAsyncIteration
            self.remaining = False
            return 42

        async def aclose(self) -> None:
            raise TimeoutError("provider close")

    async with asyncio.timeout(2), StreamPump(BrokenClose()) as pump:
        assert await anext(pump) == 42
        with pytest.raises(TimeoutError, match="provider close"):
            if poll:
                await pump.poll(0.1)
            else:
                await anext(pump)


async def test_source_cancellation_wakes_reader() -> None:
    async def cancelled():
        yield 1
        raise asyncio.CancelledError

    async with asyncio.timeout(2), StreamPump(cancelled()) as pump:
        assert await anext(pump) == 1
        with pytest.raises(asyncio.CancelledError):
            await pump.poll(0.1)


async def test_stream_cleanup_returns_when_the_source_ignores_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A source that swallows cancellation cannot hold the last join past its grace."""
    release = asyncio.Event()

    class Stuck:
        def __init__(self) -> None:
            self.entered = asyncio.Event()

        def __aiter__(self) -> "Stuck":
            return self

        async def __anext__(self) -> str:
            self.entered.set()
            await asyncio.Event().wait()
            return "unused"

        async def aclose(self) -> None:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
            raise RuntimeError("SYNTHETIC_STREAM_LEAK")

    source = Stuck()
    grace = 0.05
    pump = StreamPump(source, cleanup_seconds=grace)
    await pump.__aenter__()
    await source.entered.wait()
    close = asyncio.create_task(pump.__aexit__(None, None, None))
    caplog.set_level(logging.WARNING)
    finished = False
    left_behind = False
    try:
        await asyncio.sleep(grace * 4)
        finished = close.done()
        left_behind = pump.task is not None and not pump.task.done()
    finally:
        release.set()
        try:
            await asyncio.wait_for(close, 1)
        except RuntimeError as exc:
            if "SYNTHETIC_STREAM_LEAK" not in str(exc):
                raise
        await asyncio.sleep(0)
    assert finished
    assert left_behind
    assert pump.task is not None and pump.task.done()
    await asyncio.sleep(0)  # The done callback is scheduled, not run inline.
    assert caplog.text.count("Stream source cleanup timed out") == 1
    assert caplog.text.count("SYNTHETIC_STREAM_LEAK") == 1
