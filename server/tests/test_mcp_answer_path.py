"""Regressions for the shared answer seams, with real Oracle persistence."""

import asyncio

import httpx
import oracledb
import pytest
from answer_data import seed
from conftest import Sandbox
from test_answers import profiles as profiles
from test_answers import thread
from test_mcp import external as external
from test_mcp import http_session

from glm.answer.kinds import MAX_GENERATIONS, CitedMarkdown, Retry
from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.sse import Event
from glm.db.sql import one
from glm.llm.base import Delta, Final, Turn
from glm.llm.fake import FakeModel
from glm.store import chat


@pytest.mark.parametrize("cancel", [False, True])
async def test_abandoned_final_save_has_no_completed_verdict(db: Sandbox, profiles, cancel):
    await seed(db.registry, db.slug, [("Notebook", "A notebook keeps sources together.")])

    class FailsOnce:
        calls = 0

        async def opening(self, conn, prepared):
            pass

        async def closing(self, conn, prepared, message):
            self.calls += 1
            if self.calls == 1:
                assert message.citations and message.evidence is not None
                if cancel:
                    raise asyncio.CancelledError()
                raise RuntimeError("Final save interrupted after validation")

    hooks = FailsOnce()
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    prepared = await answers.prepare_exchange(
        db.slug, tid, MessageRequest(content="notebook sources"), hooks=hooks, auto_title=False
    )
    try:
        await answers.answer(prepared)
    except asyncio.CancelledError:
        assert cancel
    assert hooks.calls == 2
    async with db.connection() as conn:
        message = (await chat.list_messages(conn, tid)).items[-1]
    assert message.status == ("cancelled" if cancel else "failed")
    assert message.citations and message.content
    assert message.evidence is None and message.gap is None and message.suggestions == []
    assert "Model did not return valid answer metadata" not in message.warnings
    assert (await db.registry.pool(db.slug)).busy == 0
    assert (await answers.answer(prepared)).assistant_message.status == "completed"


async def test_cancelled_commit_is_visible_before_cleanup_returns(
    db: Sandbox, profiles, monkeypatch
):
    """A committed status is not a signal that the owning task returned its session."""
    started, returning, release, closed = (asyncio.Event() for _ in range(4))
    closing = False

    class Waiting(FakeModel):
        async def stream(self, system, turns, options):
            yield Delta("partial text")
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(profiles, "build", lambda _: Waiting())
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare(db.slug, await thread(db), MessageRequest(content="question"))
    original_close = answers._close
    pool = await db.registry.pool(db.slug)
    original_release = pool.release

    async def observe_close(*args):
        nonlocal closing
        closing = True
        await original_close(*args)
        closed.set()

    async def gated_release(conn):
        if closing:
            returning.set()
            await release.wait()
        await original_release(conn)

    monkeypatch.setattr(answers, "_close", observe_close)
    monkeypatch.setattr(pool, "release", gated_release)
    async with oracledb.connect_async(**db.config.connect_args()) as observer:
        task = asyncio.create_task(answers.answer(prepared))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.wait_for(returning.wait(), 5)
            row = await one(observer, "select status from messages where role='assistant'")
            assert row == {"status": "cancelled"}
            assert pool.busy == 1 and not closed.is_set() and not task.done()
        finally:
            release.set()
            if not returning.is_set():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert closed.is_set() and pool.busy == 0


async def test_cancelling_failed_save_revalidates_partial_citations_once(
    db: Sandbox, profiles, monkeypatch
):
    await seed(db.registry, db.slug, [("Notebook", "A notebook keeps sources together.")])

    class Interrupted(FakeModel):
        async def stream(self, system, turns, options):
            yield Delta("A notebook keeps sources together. [1]")
            raise RuntimeError("Provider interrupted before completion")

    class CancelsOnce:
        calls = 0

        async def opening(self, conn, prepared):
            pass

        async def closing(self, conn, prepared, message):
            self.calls += 1
            assert len(message.citations) == 1 and message.evidence is None
            if self.calls == 1:
                assert message.status == "failed"
                raise asyncio.CancelledError()
            assert message.status == "cancelled"

    monkeypatch.setattr(profiles, "build", lambda _: Interrupted())
    hooks = CancelsOnce()
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    prepared = await answers.prepare_exchange(
        db.slug, tid, MessageRequest(content="notebook sources"), hooks=hooks, auto_title=False
    )
    with pytest.raises(asyncio.CancelledError):
        await answers.answer(prepared)
    async with db.connection() as conn:
        message = (await chat.list_messages(conn, tid)).items[-1]
    assert message.status == "cancelled" and len(message.citations) == 1
    assert message.evidence is None and message.gap is None
    assert hooks.calls == 2 and (await db.registry.pool(db.slug)).busy == 0


async def test_repeated_abandon_does_not_mutate_completed_draft_warnings(db: Sandbox, profiles):
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare_exchange(db.slug, None, MessageRequest(content="question"))
    _, _, message = await answers._open(prepared)
    message.content = "Unverified text [999]"
    message.warnings = ["Existing warning"]
    composer = CitedMarkdown(prepared)
    composer.finish(message)
    assert [w.code for w in message.warning_details] == ["invalid_citation", "invalid_metadata"]
    assert message.warning_details[0].marker == 999
    for _ in range(2):
        composer.abandon(message)
        assert message.warnings == ["Existing warning", "Left invalid citation [999] as text"]
        assert [w.code for w in message.warning_details] == ["invalid_citation"]
        assert message.evidence is None and message.gap is None and message.citations == []


@pytest.mark.parametrize("deadline", [False, True])
async def test_kind_repairs_share_one_deadline_and_generation_limit(
    db: Sandbox, profiles, monkeypatch, deadline
):
    calls = 0
    closed = 0
    deadlines = []
    inspected = []

    class Drafts(FakeModel):
        async def stream(self, system, turns, options):
            nonlocal calls, closed
            assert (await db.registry.pool(db.slug)).busy == 0
            calls += 1
            try:
                yield Delta(f"draft {calls}")
                if deadline and calls == 2:
                    await asyncio.Event().wait()
                yield Final("draft", "end_turn")
            finally:
                closed += 1

    class Repairs(CitedMarkdown):
        def context_events(self):
            return [Event("test.context", {"ready": True})]

        def feed(self, text):
            return text

        async def after(self, message, attempt):
            inspected.append(attempt)
            if attempt < MAX_GENERATIONS:
                message.content = ""
            return Retry(
                turns=[Turn(role="user", content="repair")],
                events=[Event("test.repair", {"attempt": attempt})],
            )

        def finish(self, message):
            return []

    original_timeout = asyncio.timeout

    def observed_timeout(seconds):
        if seconds == profiles.settings.model_timeout:
            deadlines.append(seconds)
        return original_timeout(seconds)

    monkeypatch.setattr(profiles, "build", lambda _: Drafts())
    profiles.settings.model_timeout = 0.3 if deadline else 5
    monkeypatch.setattr("glm.answer.service.asyncio.timeout", observed_timeout)
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare_exchange(
        db.slug, None, MessageRequest(content="question"), kind=Repairs
    )
    events = [event async for event in answers.events(prepared)]
    assert calls == closed == (2 if deadline else MAX_GENERATIONS)
    assert inspected == ([1] if deadline else [1, 2, 3])
    assert deadlines == [profiles.settings.model_timeout]
    assert len([event for event in events if event.name == "test.repair"]) == (1 if deadline else 2)
    if deadline:
        assert events[-1].name == "error" and events[-1].data["code"] == "model_timeout"
    else:
        assert events[-1].name == "message.completed"
        assert events[-1].data["message"]["content"] == "draft 3"
    names = [event.name for event in events]
    assert names.index("retrieval") < names.index("test.context") < names.index("delta")
    assert (await db.registry.pool(db.slug)).busy == 0
    async with db.connection() as conn:
        counts = await one(
            conn,
            "select (select count(*) from messages) messages, "
            "(select count(*) from threads) threads, "
            "(select count(*) from retrieval_traces) traces from dual",
        )
    assert counts == {"messages": 0, "threads": 0, "traces": 0}


async def test_rest_mcp_and_completions_share_generation_capacity(external, monkeypatch):
    db, app, url, _, writer, _ = external
    answers = app.state.answers
    queued = asyncio.Event()

    class ObservedSemaphore(asyncio.Semaphore):
        waiting = 0

        async def acquire(self):
            waiting = self.locked()
            if waiting:
                self.waiting += 1
                if self.waiting == 3:
                    queued.set()
            try:
                return await super().acquire()
            finally:
                if waiting:
                    self.waiting -= 1

    answers.semaphore = ObservedSemaphore(1)
    active = 0
    maximum = 0
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class Gated(FakeModel):
        async def stream(self, system, turns, options):
            nonlocal active, maximum, calls
            active += 1
            calls += 1
            maximum = max(maximum, active)
            started.set()
            try:
                await release.wait()
                async for event in super().stream(system, turns, options):
                    yield event
            finally:
                active -= 1

    monkeypatch.setattr(answers.profiles, "build", lambda _: Gated())
    tid = await thread(db)
    async with http_session(url + "/mcp/test", writer.token) as session:
        async with httpx.AsyncClient(
            base_url=url, headers={"Authorization": "Bearer " + writer.token}, timeout=15
        ) as client:
            tasks = [
                asyncio.create_task(
                    client.post(
                        f"/api/v1/notebooks/test/threads/{tid}/messages",
                        json={"content": "太陽能板", "stream": False},
                    )
                )
            ]
            try:
                await asyncio.wait_for(started.wait(), 5)
                assert (await db.registry.pool(db.slug)).busy == 0
                tasks += [
                    asyncio.create_task(session.call_tool("ask", {"question": "太陽能板"})),
                    asyncio.create_task(
                        client.post(
                            "/v1/chat/completions",
                            json={
                                "model": "test",
                                "messages": [{"role": "user", "content": "太陽能板"}],
                            },
                        )
                    ),
                    asyncio.create_task(
                        client.post(
                            "/v1/chat/completions",
                            json={
                                "model": "test",
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": (
                                            "Generate a title for this conversation "
                                            "about solar panels"
                                        ),
                                    }
                                ],
                            },
                        )
                    ),
                ]
                # All three adapters must queue on the very same semaphore, including
                # utility generation. No timing-based assertion about which wins.
                await asyncio.wait_for(queued.wait(), 5)
                assert calls == 1 and maximum == 1
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            assert len(results) == 4
            for result in results:
                assert not isinstance(result, BaseException), result
                if isinstance(result, httpx.Response):
                    assert result.status_code == 200, result.text
                else:
                    assert not result.isError
    assert active == 0 and maximum == 1
    assert (await db.registry.pool(db.slug)).busy == 0
