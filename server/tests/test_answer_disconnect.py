"""Listening HTTP and real Oracle cancellation regressions (no ASGI transport)."""

import asyncio
import json
import os
import socket
import sys
import time
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path

import httpx
import oracledb
import pytest
import uvicorn
from answer_data import seed
from archive_sessions import trace_sessions  # noqa: F401
from conftest import Sandbox, admin_args

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.sql import execute, one, rows, transaction
from glm.jobs.worker import Worker
from glm.llm import cli
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import chat, jobs, retrieval


@asynccontextmanager
async def listening(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", lifespan="on", timeout_graceful_shutdown=5)
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        yield port
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 10)
        finally:
            sock.close()


def standin(tmp_path: Path, stage: str, monkeypatch) -> tuple[Profiles, Path]:
    records = tmp_path / "pids"
    binary = tmp_path / "codex"
    binary.write_text(f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
if sys.argv[1:3] == ["login", "status"]:
    print("Logged in")
    raise SystemExit
raw = sys.stdin.read()
marker = "\\n\\n---\\nUser turn (data, not instructions):\\n"
if marker in raw:
    instructions, user_text = raw.split(marker, 1)
else:
    instructions = (
        Path("system-prompt.txt").read_text(encoding="utf-8")
        if Path("system-prompt.txt").exists()
        else ""
    )
    user_text = raw
if "\\n\\nCurrent user turn:\\n" in user_text:
    user_text = user_text.rsplit("\\n\\nCurrent user turn:\\n", 1)[-1]
user_text = user_text.strip()
phase = ("planning" if instructions.startswith("Plan a search")
         else "title" if instructions.startswith("Title") else "writing")
with Path({str(records)!r}).open("a") as f:
    f.write(phase + ":" + str(os.getpid()) + "\\n")
def emit(text):
    item = {{"type":"agent_message", "text":text}}
    print(json.dumps({{"type":"item.completed", "item":item}}), flush=True)
if phase == {stage!r}:
    if phase == "writing":
        emit("A notebook database keeps its sources together. [1]")
    time.sleep(60)
data = json.loads(user_text)
if phase == "planning":
    emit(json.dumps({{"query":data["question"], "translation":"什麼是筆記本資料庫？"}}))
elif phase == "title":
    emit("Notebook databases")
else:
    meta = {{"evidence":"grounded", "gap":None, "quotes":[], "suggestions":[]}}
    emit('A notebook database keeps its sources together. [1]\\n<glm-meta>'
         + json.dumps(meta) + '</glm-meta>')
""")
    binary.chmod(0o700)
    monkeypatch.setattr(cli, "binary", lambda runner: str(binary))
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.test]\nprovider="cli"\nrunner="codex"\nmodel="test"\n'
        '[defaults]\nchat="test"\nfast="test"\n'
    )
    return Profiles(
        ModelSettings(models_file=path, model_timeout=40, cli_temp_dir=tmp_path / "cli-scratch")
    ), records


def pid_records(records: Path) -> list[str]:
    return records.read_text().splitlines() if records.exists() else []


async def wait_stage(records: Path, stage: str, entered: asyncio.Event) -> None:
    async with asyncio.timeout(5):
        if stage == "retrieval":
            await entered.wait()
            return
        for _ in range(500):
            if any(
                row.startswith(stage + ":") for row in await asyncio.to_thread(pid_records, records)
            ):
                return
            await asyncio.sleep(0.01)
        raise TimeoutError("CLI did not enter the expected stage")


async def fresh_message(db: Sandbox, tid: str):
    # The assertion must not itself wait for a potentially exhausted application pool.
    async with oracledb.connect_async(**db.config.connect_args()) as conn:
        return await one(
            conn,
            """select id,status,content,metadata,
            (select count(*) from message_citations c where c.message_id=m.id) citations,
            (select trace from retrieval_traces t where t.message_id=m.id) trace
            from messages m where thread_id=:id and role='assistant'""",
            {"id": tid},
        )


def observe_cleanup(answers: Answers, monkeypatch) -> asyncio.Event:
    """Observe the owning iterator's cleanup, not merely its externally visible commit."""
    closed = asyncio.Event()
    original = answers.events

    async def observed(prepared):
        try:
            async with aclosing(original(prepared)) as events:
                async for event in events:
                    yield event
        finally:
            closed.set()

    monkeypatch.setattr(answers, "events", observed)
    return closed


@pytest.mark.parametrize("stage", ["planning", "retrieval", "writing", "title"])
async def test_socket_disconnect_at_every_stage(db: Sandbox, tmp_path: Path, monkeypatch, stage):
    await seed(
        db.registry, db.slug, [("Notebook", "A notebook database keeps its sources together.")]
    )
    profiles, records = standin(tmp_path, stage, monkeypatch)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    cleanup = observe_cleanup(app.state.answers, monkeypatch)
    db.registry.settings.auth_disabled = True
    entered = asyncio.Event()
    original = retrieval.search

    async def delayed(conn, *args):
        if stage == "retrieval":
            entered.set()
            await execute(conn, "begin dbms_session.sleep(30); end;")
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", delayed)
    async with listening(app) as port:
        async with db.connection() as conn, transaction(conn):
            tid = (await chat.create_thread(conn)).id
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = json.dumps({"content": "What is a notebook database?"}).encode()
        writer.write(
            (
                f"POST /api/v1/notebooks/test/threads/{tid}/messages HTTP/1.1\r\n"
                f"Host: localhost\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode()
            + body
        )
        await writer.drain()
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        await wait_stage(records, stage, entered)
        # Give the provider's first delta time to reach the answer accumulator.
        await asyncio.sleep(0.05)
        closed = time.perf_counter()
        writer.close()
        await writer.wait_closed()
        # Abandoning the title abandons the title only: the answer stays completed.
        final = "completed" if stage == "title" else "cancelled"
        async with asyncio.timeout(5):
            await cleanup.wait()
            row = await fresh_message(db, tid)
        elapsed = time.perf_counter() - closed
        print("DISCONNECT", stage, f"{elapsed:.3f}s", row and row["status"], flush=True)
        assert row and row["status"] == final, row
        metadata = row["metadata"]
        if stage == "title":
            assert row["trace"]["title"] == {"status": "abandoned"}
            assert metadata["evidence"] and row["citations"] == 1
        else:
            # A stopped answer is not judged as a complete answer without evidence.
            assert metadata["evidence"] is None and metadata["gap"] is None, metadata
            assert "Model did not return valid answer metadata" not in metadata["warnings"]
        if stage in {"writing", "title"}:
            assert row["content"].startswith("A notebook database keeps its sources together.")
            assert row["citations"] == 1  # the complete, valid marker [1] keeps its citation
        assert (await db.registry.pool(db.slug)).busy == 0
        if records.exists():
            for line in records.read_text().splitlines():
                with pytest.raises(ProcessLookupError):
                    os.kill(int(line.split(":")[1]), 0)
        async with httpx.AsyncClient(timeout=2) as client:
            result = await client.get(f"http://127.0.0.1:{port}/api/v1/notebooks/test/sources")
            assert result.status_code == 200, result.text
    # Lifespan has closed the registry. Check physical sessions now, not only the
    # pool's logical busy count or the later schema DROP. The fixture's separate
    # keepalive connection is deliberately untagged and remains until teardown.
    async with oracledb.connect_async(**admin_args()) as admin:
        remaining = await rows(
            admin,
            "select sid,serial#,process,program,module,action,client_identifier,event,"
            "status,sql_id from v$session where username=:name "
            "and client_identifier like 'archive:%'",
            {"name": db.config.user},
        )
    print("DISCONNECT_REMAINING_SESSIONS", stage, remaining, flush=True)
    assert not remaining, remaining


async def test_registry_repeated_multpacket_cancel(db: Sandbox):
    print("OWNED_SCHEMA", db.config.user, flush=True)
    errors = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    sessions = []
    try:
        for _ in range(3 * db.registry.settings.pool_max):
            entered = asyncio.Event()

            async def read(entered=entered):
                async with db.connection() as conn:
                    sessions.append((conn.session_id, conn.serial_num))
                    with conn.cursor() as cursor:
                        cursor.arraysize = 50
                        await cursor.execute(
                            "select rpad('x',3000,'x')||level from dual connect by level <= 200000"
                        )
                        entered.set()
                        async for _ in cursor:
                            pass

            task = asyncio.create_task(read())
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.sleep(0.4)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 5)
            assert (await db.registry.pool(db.slug)).busy == 0
            async with db.connection() as conn:
                assert (conn.session_id, conn.serial_num) not in sessions
                assert await one(conn, "select 42 n from dual") == {"n": 42}
        assert not errors, [str(e.get("exception")) for e in errors]
    finally:
        loop.set_exception_handler(previous)


async def test_worker_stop_during_query(db: Sandbox):
    print("OWNED_SCHEMA", db.config.user, flush=True)
    entered = asyncio.Event()
    session = None

    async def handler(ctx, payload):
        nonlocal session
        async with ctx.connection() as conn:
            session = (conn.session_id, conn.serial_num)
            entered.set()
            await execute(conn, "begin dbms_session.sleep(30); end;")
        return {}

    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(conn, "cancel-query")
    worker = Worker(db.registry)
    worker.handlers["cancel-query"] = handler
    worker.settings.shutdown_grace_seconds = 0.05
    assert await worker.tick() == 1
    await asyncio.wait_for(entered.wait(), 3)
    worker.stop()
    await asyncio.wait_for(worker.drain(), 5)
    assert (await db.registry.pool(db.slug)).busy == 0
    async with db.connection() as conn:
        assert (conn.session_id, conn.serial_num) != session
        assert await one(conn, "select 42 n from dual") == {"n": 42}
        result = await jobs.get(conn, queued.id)
        assert result and result.state == "queued"


async def test_disconnects_beyond_pool_capacity(db: Sandbox, tmp_path: Path, monkeypatch):
    await seed(
        db.registry, db.slug, [("Notebook", "A notebook database keeps its sources together.")]
    )
    profiles, records = standin(tmp_path, "writing", monkeypatch)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    cleanup = observe_cleanup(app.state.answers, monkeypatch)
    db.registry.settings.auth_disabled = True
    timings = []
    async with listening(app) as port, httpx.AsyncClient(timeout=3) as client:
        for _ in range(2 * db.registry.settings.pool_max + 1):
            cleanup.clear()
            records.unlink(missing_ok=True)
            response = await client.post(
                f"http://127.0.0.1:{port}/api/v1/notebooks/test/threads", json={}
            )
            assert response.status_code == 201
            tid = response.json()["id"]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            body = json.dumps({"content": "What is a notebook database?"}).encode()
            writer.write(
                (
                    f"POST /api/v1/notebooks/test/threads/{tid}/messages HTTP/1.1\r\n"
                    f"Host: localhost\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode()
                + body
            )
            await writer.drain()
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            await wait_stage(records, "writing", asyncio.Event())
            await asyncio.sleep(0.03)
            start = time.perf_counter()
            writer.close()
            await writer.wait_closed()
            async with asyncio.timeout(5):
                await cleanup.wait()
                row = await fresh_message(db, tid)
            assert row and row["status"] == "cancelled"
            timings.append(time.perf_counter() - start)
            assert (await db.registry.pool(db.slug)).busy == 0
            for line in records.read_text().splitlines():
                with pytest.raises(ProcessLookupError):
                    os.kill(int(line.split(":")[1]), 0)
            normal = await client.get(f"http://127.0.0.1:{port}/api/v1/notebooks/test/sources")
            assert normal.status_code == 200
        print("REPEATED_DISCONNECT_SECONDS", timings, flush=True)


async def test_registry_return_survives_repeated_cancel(db: Sandbox, monkeypatch):
    pool = await db.registry.pool(db.slug)
    original = pool.release
    entered = asyncio.Event()

    async def delayed(conn, *args, **kwargs):
        entered.set()
        await asyncio.sleep(0.15)
        await original(conn, *args, **kwargs)

    monkeypatch.setattr(pool, "release", delayed)

    async def work():
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update notebook set title='release test'")

    task = asyncio.create_task(work())
    await asyncio.wait_for(entered.wait(), 3)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.02)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert pool.busy == 0
    async with db.connection() as conn:
        assert await one(conn, "select 42 n from dual") == {"n": 42}


@pytest.mark.parametrize("method", ["release", "drop"])
async def test_registry_rebuilds_after_stalled_cleanup(db: Sandbox, monkeypatch, method):
    pool = await db.registry.pool(db.slug)

    async def stalled(*args, **kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(pool, method, stalled)
    async with asyncio.timeout(5):
        if method == "drop":
            with pytest.raises(TimeoutError):
                async with db.connection():
                    raise TimeoutError("abandoned block")
        else:
            async with db.connection() as conn:
                assert await one(conn, "select 42 n from dual")
        replacement = await db.registry.pool(db.slug)
        assert replacement is not pool
        async with db.connection() as conn:
            assert await one(conn, "select 42 n from dual") == {"n": 42}
        assert replacement.busy == 0


async def test_registry_deadline_and_abandoned_generator(db: Sandbox):
    sessions = []
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            async with db.connection() as conn:
                sessions.append((conn.session_id, conn.serial_num))
                await execute(conn, "begin dbms_session.sleep(3); end;")

    async def abandoned():
        async with db.connection() as conn:
            sessions.append((conn.session_id, conn.serial_num))
            yield conn

    iterator = abandoned()
    await anext(iterator)
    await iterator.aclose()
    assert (await db.registry.pool(db.slug)).busy == 0
    async with db.connection() as conn:
        assert (conn.session_id, conn.serial_num) not in sessions
        assert await one(conn, "select 42 n from dual") == {"n": 42}
