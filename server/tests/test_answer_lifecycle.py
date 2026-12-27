import asyncio
import json
import time

import httpx
from conftest import Sandbox
from test_answer_disconnect import listening
from test_answers import profiles as profiles
from test_answers import thread

from glm.answer.service import Answers
from glm.answer.settings import AnswerSettings
from glm.answer.types import MessageRequest, ModelRef
from glm.api.app import create_app
from glm.db.sql import execute, transaction
from glm.dto import SourceCreate, new_id
from glm.ingest import service as ingest
from glm.jobs.worker import Worker
from glm.llm.base import Delta, Final
from glm.llm.fake import FakeModel
from glm.store import chat, sources


async def ingest_note(db: Sandbox, text: str) -> str:
    async with db.connection() as conn, transaction(conn):
        result = await ingest.create(
            conn, SourceCreate(kind="note", title=text[:20], media_type="text/plain"), text.encode()
        )
    worker = Worker(db.registry)
    for _ in range(10):
        if not await worker.tick():
            break
        await worker.drain()
    async with db.connection() as conn:
        source = await sources.get(conn, result["source"]["id"])
        assert source and source.status == "ready"
        assert isinstance(source.metadata["han_ratio"], (float, int))
    return source.id


async def test_ingested_language_gate_and_progress(db: Sandbox, profiles, monkeypatch):
    await ingest_note(db, "A notebook database keeps its sources together.")
    fake = FakeModel()
    monkeypatch.setattr(profiles, "build", lambda _: fake)
    answers = Answers(db.registry, profiles)

    async def ask():
        prepared = await answers.prepare(
            db.slug, await thread(db), MessageRequest(content="What is a notebook database?")
        )
        return [e async for e in answers.events(prepared)]

    events = await ask()
    assert not any(system.startswith("Plan") for system, _ in fake.calls)
    assert [e.data["stage"] for e in events if e.name == "progress"] == ["searching", "writing"]
    await ingest_note(db, "筆記本資料庫將來源集中保存在一起。")
    events = await ask()
    assert sum(system.startswith("Plan") for system, _ in fake.calls) == 1
    assert [e.data["stage"] for e in events if e.name == "progress"] == [
        "planning",
        "searching",
        "writing",
    ]
    assert all(e.data["elapsed_ms"] >= 0 for e in events if e.name == "progress")
    completed = next(e.data["message"] for e in events if e.name == "message.completed")
    async with db.connection() as conn:
        trace = await chat.get_trace(conn, completed["id"])
    assert trace["planning"]["status"] == "expanded"
    assert trace["stages_ms"]["first_text"] >= trace["stages_ms"]["planning"]
    assert all(v is not None and v >= 0 for v in trace["stages_ms"].values())
    print(
        "TIMING_EXAMPLE",
        json.dumps({"planning": trace["planning"], "timing_ms": trace["stages_ms"]}),
        flush=True,
    )


async def test_writing_heartbeat_and_provider_deadline(db: Sandbox, profiles, monkeypatch):
    await ingest_note(db, "Notebook sources stay together.")
    closed = asyncio.Event()

    class Thinking(FakeModel):
        async def stream(self, system, turns, options):
            if system.startswith("Title"):
                yield Delta("Title")
                yield Final("Title", "end_turn")
                return
            try:
                await asyncio.sleep(0.3)
                yield Delta("First text.")
                await asyncio.sleep(30)
            finally:
                closed.set()

    monkeypatch.setattr(profiles, "build", lambda _: Thinking())
    profiles.settings.model_timeout = 0.6
    answers = Answers(db.registry, profiles, AnswerSettings(answer_progress_interval=0.08))
    app = create_app(registry=db.registry)
    app.state.answers = answers
    db.registry.settings.auth_disabled = True
    async with listening(app) as port, httpx.AsyncClient(timeout=5) as client:
        tid = (
            await client.post(f"http://127.0.0.1:{port}/api/v1/notebooks/test/threads", json={})
        ).json()["id"]
        response = await client.post(
            f"http://127.0.0.1:{port}/api/v1/notebooks/test/threads/{tid}/messages",
            json={"content": "Notebook sources"},
        )
        data = [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ]
        progress = [item for item in data if item.get("stage") == "writing"]
        assert len(progress) >= 3
        assert [p["elapsed_ms"] for p in progress] == sorted(p["elapsed_ms"] for p in progress)
        final = data[-1]
        assert final["code"] == "model_timeout" and final["message"]["status"] == "failed"
        assert final["message"]["content"] == "First text."
        assert closed.is_set() and (await db.registry.pool(db.slug)).busy == 0


async def test_provider_timeout_fails_at_once(db: Sandbox, profiles, monkeypatch):
    """A provider's own TimeoutError is a failure now, not a quiet stream to wait out."""
    await ingest_note(db, "Notebook sources stay together.")

    class GivesUp(FakeModel):
        async def stream(self, system, turns, options):
            yield Delta("First text.")
            await asyncio.sleep(0.05)
            raise TimeoutError("provider gave up")

    monkeypatch.setattr(profiles, "build", lambda _: GivesUp())
    profiles.settings.model_timeout = 30
    answers = Answers(db.registry, profiles, AnswerSettings(answer_progress_interval=0.5))
    prepared = await answers.prepare(
        db.slug, await thread(db), MessageRequest(content="Notebook sources")
    )
    started = time.perf_counter()
    events = [e async for e in answers.events(prepared)]
    assert time.perf_counter() - started < 5
    assert events[-1].name == "error" and events[-1].data["code"] == "model_timeout"
    assert events[-1].data["message"]["status"] == "failed"
    assert events[-1].data["message"]["content"] == "First text."
    assert (await db.registry.pool(db.slug)).busy == 0


async def orphan(db: Sandbox, *, age: float, lifetime: float | None):
    async with db.connection() as conn, transaction(conn):
        tid = (await chat.create_thread(conn)).id
        _, assistant = await chat.start_exchange(
            conn,
            tid,
            "question",
            ModelRef(profile="fake", provider="fake", model="fake"),
            generation_seconds=lifetime,
        )
        await execute(
            conn,
            "update messages set created_at=systimestamp-numtodsinterval(:age,'SECOND'), "
            "content='saved partial text' where id=:id",
            {"age": age, "id": assistant.id},
        )
    return tid, assistant


async def test_age_recovery_on_startup_and_read(db: Sandbox, profiles):
    expired_tid, expired = await orphan(db, age=600, lifetime=None)
    live_tid, live = await orphan(db, age=300, lifetime=600)  # another writer's longer limit
    answers = Answers(db.registry, profiles)
    app = create_app(registry=db.registry)
    app.state.answers = answers
    db.registry.settings.auth_disabled = True
    async with listening(app) as port, httpx.AsyncClient(timeout=5) as client:
        async with db.connection() as conn:
            value = await chat.get_message(conn, expired.id)
            assert value.status == "failed" and value.error and value.error["code"] == "interrupted"
            assert value.content == "saved partial text"
            assert (await chat.get_message(conn, live.id)).status == "streaming"
        tid, aged = await orphan(db, age=600, lifetime=240)
        result = await client.get(
            f"http://127.0.0.1:{port}/api/v1/notebooks/test/threads/{tid}/messages"
        )
        assert result.status_code == 200
        message = result.json()["items"][-1]
        assert message["status"] == "failed" and message["error"]["code"] == "interrupted"
        async with db.connection() as conn, transaction(conn):
            aged.status = "completed"
            await chat.finish(conn, aged, {})  # late writer cannot resurrect an expired message
            assert (await chat.get_message(conn, aged.id)).status == "failed"
            assert (await chat.get_message(conn, live.id)).status == "streaming"
        # A new question can proceed after startup recovered the dead writer.
        assert (
            await answers.prepare(db.slug, expired_tid, MessageRequest(content="next"))
        ).thread_id == expired_tid


async def test_recover_interrupted_keeps_nested_metadata_readable(conn):
    thread = await chat.create_thread(conn, "C1c recovery")
    model = ModelRef(profile="fake", provider="fake", model="fake")
    message_id = new_id()
    await execute(
        conn,
        """insert into messages(id,thread_id,role,content,status,metadata)
        values(:id,:thread,'assistant',:content,'streaming',:metadata)""",
        {
            "id": message_id,
            "thread": thread.id,
            "content": "partial answer",
            "metadata": {"provenance": None, "model": model.model_dump()},
        },
    )
    before = await chat.get_message(conn, message_id)
    assert before.model == model and before.status == "streaming"

    assert await chat.recover_interrupted(conn, thread_id=thread.id, max_age_seconds=0) == 1

    after = await chat.get_message(conn, message_id)
    assert after.model == model and after.provenance == "derived"
    assert after.status == "failed" and after.error and after.error["code"] == "interrupted"


async def test_sse_closes_generator_once(db: Sandbox):
    from fastapi import FastAPI, Request

    from glm.api.sse import Event, stream

    app = FastAPI()
    calls = []
    done = asyncio.Event()

    async def events():
        try:
            yield Event("job.progress", {"done": 0})
            await asyncio.sleep(30)
        finally:
            calls.append("closed")
            async with db.connection() as conn:
                await execute(conn, "begin dbms_session.sleep(0.1); end;")
            done.set()

    @app.get("/test-events")
    async def route(request: Request):
        return stream(request, events(), 0.05)

    async with listening(app) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /test-events HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        await asyncio.wait_for(reader.readuntil(b"job.progress"), 3)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(done.wait(), 3)
        assert calls == ["closed"] and (await db.registry.pool(db.slug)).busy == 0
        assert not [t for t in asyncio.all_tasks() if t.get_name() == "glm-stream" and not t.done()]


async def test_cli_json_reports_plan_and_stage_timings(db: Sandbox, profiles, monkeypatch):
    from test_cli import invoke

    await ingest_note(db, "Notebook sources stay together.")
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles.settings.models_file))
    result = await asyncio.wait_for(invoke(db, "ask", "test", "Notebook sources", "--json"), 10)
    assert result["message"]["status"] == "completed"
    assert result["planning"]["status"] == "skipped"
    assert result["planning"]["reason"] == "sources_match_question_language"
    assert all(
        result["timing_ms"][key] >= 0 for key in ("planning", "search", "first_text", "total")
    )
    print(
        "CLI_JSON_TIMING",
        json.dumps({"planning": result["planning"], "timing_ms": result["timing_ms"]}),
        flush=True,
    )


async def test_killed_writer_recovers_on_service_start(db: Sandbox, profiles):
    import os
    import sys

    script = """import asyncio, json
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.store import chat
from glm.answer.types import ModelRef
async def main():
    registry = DatabaseRegistry()
    async with registry.connection("test") as conn, transaction(conn):
        thread = await chat.create_thread(conn)
        _, message = await chat.start_exchange(conn, thread.id, "interrupted question",
            ModelRef(profile="fake",provider="fake",model="fake"), generation_seconds=1)
    print(json.dumps({"id":message.id,"thread_id":thread.id}),flush=True)
    await asyncio.Event().wait()
asyncio.run(main())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout
        info = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
        async with db.connection() as conn:
            assert (await chat.get_message(conn, info["id"])).status == "streaming"
        process.kill()
        assert await asyncio.wait_for(process.wait(), 3) == -9
        await asyncio.sleep(1.1)
        app = create_app(registry=db.registry)
        app.state.answers = Answers(db.registry, profiles)
        db.registry.settings.auth_disabled = True
        async with listening(app) as port, httpx.AsyncClient(timeout=3) as client:
            result = await client.get(
                f"http://127.0.0.1:{port}/api/v1/notebooks/test/threads/"
                f"{info['thread_id']}/messages"
            )
            message = result.json()["items"][-1]
            assert message["status"] == "failed" and message["error"]["code"] == "interrupted"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
