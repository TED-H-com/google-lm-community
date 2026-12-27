"""ONNX operation deadlines observed on real Oracle calls, including cancellation."""

import asyncio
import threading
from pathlib import Path
from typing import Any

import oracledb
import pytest
from conftest import Sandbox

from glm.db import embedding, models
from glm.db.sql import one


@pytest.mark.onnx
async def test_onnx_work_uses_its_budget_and_restores_query_deadline(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Distinct overrides verify configuration without shortening production budgets.
    monkeypatch.setenv("GLM_ONNX_LOAD_CALL_SECONDS", "601")
    monkeypatch.setenv("GLM_EMBED_CALL_SECONDS", "121")
    observed: dict[str, list[int]] = {"load": [], "embed": [], "ordinary": []}
    original = oracledb.AsyncCursor.execute

    async def counted(
        cursor: oracledb.AsyncCursor, statement: str, *args: Any, **kwargs: Any
    ) -> Any:
        sql = statement.lower()
        if "dbms_vector.load_onnx_model" in sql:
            observed["load"].append(cursor.connection.call_timeout)
        elif "vector_embedding(" in sql:
            observed["embed"].append(cursor.connection.call_timeout)
        elif sql == "select 42 n from dual":
            observed["ordinary"].append(cursor.connection.call_timeout)
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    async with db.connection() as conn:
        previous = conn.call_timeout
        await models.load(conn, await models.fetch(db.registry.settings))
        assert conn.call_timeout == previous
        vectors = await embedding.embed_batch(conn, models.MODEL_NAME, ["query: 臺灣 😀𠮷"])
        assert len(vectors) == 1 and len(vectors[0]) == 384
        assert conn.call_timeout == previous
        # Exercise the >4000-byte path as well as JSON_TABLE batching.
        vectors = await embedding.embed_batch(conn, models.MODEL_NAME, ["passage: 臺灣" * 600])
        assert len(vectors) == 1 and len(vectors[0]) == 384
        assert conn.call_timeout == previous
        with pytest.raises(oracledb.DatabaseError):
            await embedding.embed_batch(conn, "MISSING_MODEL", ["query: missing"])
        assert conn.call_timeout == previous
        assert await one(conn, "select 42 n from dual") == {"n": 42}
    assert observed == {"load": [601_000], "embed": [121_000] * 3, "ordinary": [previous]}


async def test_embedding_budget_does_not_delay_cancellation(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = oracledb.AsyncCursor.execute
    entered = asyncio.Event()

    async def delayed(
        cursor: oracledb.AsyncCursor, statement: str, *args: Any, **kwargs: Any
    ) -> Any:
        if "vector_embedding(" in statement.lower():
            entered.set()
            # A real in-flight Oracle call; never substitute a mocked database result.
            await original(cursor, "begin dbms_session.sleep(180); end;")
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", delayed)

    async def work() -> None:
        async with db.connection() as conn:
            await embedding.embed_batch(conn, models.MODEL_NAME, ["query: cancelled"])

    task = asyncio.create_task(work())
    try:
        await asyncio.wait_for(entered.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            # Session disposal allows 35 s for rollback/logoff plus driver cancellation.
            # Still much shorter than either the 120 s inference limit or the SQL sleep.
            await asyncio.wait_for(task, 40)
        assert (await db.registry.pool(db.slug)).busy == 0
        async with db.connection() as conn:
            assert conn.call_timeout == int(db.registry.settings.query_timeout * 1000)
            assert await one(conn, "select 42 n from dual") == {"n": 42}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_models_load_verifies_file_off_event_loop(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_model = tmp_path / "wrong.onnx"
    bad_model.write_bytes(b"not-the-onnx-model")
    loop_thread = threading.current_thread()
    original_verify = models.verify_file
    verify_threads: list[threading.Thread] = []

    def tracked_verify(path: Path) -> Path:
        verify_threads.append(threading.current_thread())
        return original_verify(path)

    monkeypatch.setattr(models, "verify_file", tracked_verify)
    async with db.connection() as conn:
        with pytest.raises(ValueError, match="SHA-256"):
            await models.load(conn, bad_model)
    assert len(verify_threads) == 1
    assert verify_threads[0] is not loop_thread


@pytest.mark.parametrize("cancel", [False, True])
async def test_model_verification_stops_waiting_without_using_connection(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    path = tmp_path / "model.onnx"
    path.write_bytes(b"invalid")
    original_verify = models.verify_file
    deadline = asyncio.Timeout(None)

    def blocked_verify(path: Path) -> Path:
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(15), "Test must release verifier thread"
            return original_verify(path)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(models, "verify_file", blocked_verify)
    async with db.connection() as conn:

        async def load():
            async with deadline:
                await models.load(conn, path)

        running = asyncio.create_task(load())
        try:
            await asyncio.wait_for(started.wait(), 10)
            if cancel:
                running.cancel()
            else:
                deadline.reschedule(loop.time())
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await asyncio.wait_for(running, 5)
            assert not release.is_set()
            assert not await models.present(conn)
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 5)
            await asyncio.gather(running, return_exceptions=True)
        assert not await models.present(conn)
