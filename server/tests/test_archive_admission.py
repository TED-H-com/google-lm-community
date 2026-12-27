"""Restore admission must precede reads of tables that destructive DDL replaces."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import oracledb
import pytest
from archive_support import api_client
from conftest import Sandbox
from test_foundation import _e12_during_first_ddl, _e12_reset_pool
from typer.testing import CliRunner

from glm.api.app import create_app
from glm.archive.fence import maintenance
from glm.archive.restore import target_state
from glm.cli.main import app
from glm.db import migrations
from glm.db.registry import DatabaseRegistry
from glm.db.sql import error_code, execute, one
from glm.dto import new_id
from glm.jobs.worker import Worker
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings
from glm.store import archive as store
from glm.store import archive_fence


async def test_absent_fence_allows_reads_without_a_shared_lock(raw_db: Sandbox) -> None:
    async with raw_db.connection() as conn:
        assert await archive_fence.readable(conn)
        assert not await archive_fence.shared(conn)


@pytest.mark.parametrize("state", ["open", "closed", "missing"])
async def test_readable_requires_an_open_fence_row(db: Sandbox, state: str) -> None:
    async with db.connection() as conn:
        if state == "closed":
            await execute(conn, "update archive_fence set closed=1 where singleton=1")
        elif state == "missing":
            await execute(conn, "delete from archive_fence where singleton=1")
        assert await archive_fence.readable(conn) is (state == "open")
        assert await archive_fence.shared(conn)
        if state == "closed":
            with pytest.raises(oracledb.DatabaseError, match="ORA-20091"):
                await execute(conn, "update notebook set title=title")
        await conn.rollback()


@maintenance
async def drop_marked_target(db: Sandbox) -> None:
    # Stop at the real destructive boundary, retaining only the mark and fence.
    # Each fixture owns its schema; no mocked database results or external writers.
    async with db.connection() as conn:
        assert await store.set_mark(
            conn,
            restore_id=new_id(),
            state="restoring",
            phase="preparing",
            actor="user:cli",
            archive={},
            target={"dropped": True},
        )
        # Preparing the destructive boundary is fixture DDL, not a query-deadline check.
        with call_limit(conn, OpsSettings().migration_call_seconds):
            await store.drop_schema(conn, store.Calls())


@pytest.fixture
async def restoring_db(db: Sandbox) -> Sandbox:
    await drop_marked_target(db)
    db.registry.invalidate(db.slug)
    return db


@pytest.mark.parametrize("inspection", ["restore", "read"])
async def test_inspection_holds_fence_until_transaction_ends(db: Sandbox, inspection: str) -> None:
    # An independent registry must contend in Oracle, not just in this process.
    other = DatabaseRegistry(db.registry.settings)
    try:
        async with db.connection() as conn:
            if inspection == "restore":
                assert (await target_state(conn, for_restore=True))["state"] == "ready"
            else:
                assert await archive_fence.readable(conn)
            async with other.connection(db.slug) as contender:
                with pytest.raises(oracledb.DatabaseError) as error:
                    await execute(contender, "lock table archive_fence in exclusive mode nowait")
                assert error_code(error.value) == 54
            await conn.rollback()
        async with other.connection(db.slug) as contender:
            assert (await target_state(contender))["state"] == "ready"
    finally:
        await other.close()


async def test_registry_and_api_refuse_dropped_restore(restoring_db: Sandbox) -> None:
    db = restoring_db
    info = await db.registry.probe(db.slug, force=True, include_counts=True)
    assert info.state == "needs_migration"
    assert info.error is None
    http, _ = await api_client(db)
    async with http:
        response = await http.get(f"/api/v1/notebooks/{db.slug}/stats")
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "restore_incomplete"


async def test_cached_listing_checks_mark_before_counts(db: Sandbox) -> None:
    db.registry.settings.readiness_ttl = 300
    assert (await db.registry.probe(db.slug)).state == "ready"
    await drop_marked_target(db)
    # A restore in another process cannot invalidate this registry's cached readiness.
    info = await db.registry.probe(db.slug, include_counts=True)
    assert info.state == "needs_migration"
    assert info.error is None


async def test_worker_skips_dropped_restore(
    restoring_db: Sandbox, caplog: pytest.LogCaptureFixture
) -> None:
    worker = Worker(restoring_db.registry)
    assert await worker.tick() == 0
    await worker.drain()
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize(
    "command",
    [
        ["db", "init", "test", "--title", "Refused", "--embedding", "fake"],
        ["db", "migrate", "test"],
        ["db", "check", "test"],
        ["db", "stats", "test"],
        ["archive", "status", "test"],
        ["archive", "restore-clear", "test"],
        ["archive", "export", "test"],
    ],
    ids=["init", "migrate", "check", "stats", "status", "clear", "export"],
)
async def test_cli_refuses_dropped_restore(
    restoring_db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]
) -> None:
    monkeypatch.setenv("GLM_DATABASES_FILE", str(restoring_db.path))
    if command[1] == "export":
        command = [*command, "--output", str(tmp_path / "refused.glma"), "--without-credentials"]
    result = await asyncio.to_thread(CliRunner().invoke, app, command)
    assert result.exit_code in {1, 4}, result.output
    assert "restore" in result.output.lower(), result.output
    assert "ORA-00942" not in result.output, result.output


async def _hold_fence(
    registry: DatabaseRegistry, slug: str, seconds: float
) -> tuple[asyncio.Event, asyncio.Task[None]]:
    """Lock ARCHIVE_FENCE exclusively, then release after ``seconds`` or when cancelled."""
    locked = asyncio.Event()

    async def hold() -> None:
        async with registry.connection(slug) as locker:
            await execute(locker, "lock table archive_fence in exclusive mode")
            locked.set()
            try:
                await asyncio.sleep(seconds)
            finally:
                await locker.rollback()

    task = asyncio.create_task(hold())
    await asyncio.wait_for(locked.wait(), 10)
    return locked, task


async def test_e12c_closed_fence_is_not_readable_without_waiting(db: Sandbox) -> None:
    """A closed fence answers while another session holds the table exclusively."""
    async with db.connection() as conn:
        await execute(conn, "update archive_fence set closed=1 where singleton=1")
        await conn.commit()
    other = DatabaseRegistry(db.registry.settings)
    task: asyncio.Task[None] | None = None
    try:
        _, task = await _hold_fence(other, db.slug, 3)
        async with db.connection() as reader:
            started = time.monotonic()
            assert await archive_fence.readable(reader) is False
            elapsed = time.monotonic() - started
        assert elapsed < 1, elapsed
    finally:
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await other.close()


async def test_e12c_open_fence_waits_and_stays_readable(db: Sandbox) -> None:
    """An open fence still takes the share lock, so a one-second exclusive hold is waited out."""
    other = DatabaseRegistry(db.registry.settings)
    task: asyncio.Task[None] | None = None
    try:
        _, task = await _hold_fence(other, db.slug, 1)
        async with db.connection() as reader:
            started = time.monotonic()
            assert await archive_fence.readable(reader) is True
            elapsed = time.monotonic() - started
            await task
            task = None
            async with other.connection(db.slug) as contender:
                with pytest.raises(oracledb.DatabaseError) as error:
                    await execute(contender, "lock table archive_fence in exclusive mode nowait")
                assert error_code(error.value) == 54
        assert elapsed >= 0.5, elapsed
        assert elapsed < 4, elapsed
    finally:
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await other.close()


async def _plant_failed_final_migration(db: Sandbox) -> None:
    """set_mark closes the fence in the same call that writes the failed final-migration mark."""
    async with db.connection() as conn:
        assert await store.set_mark(
            conn,
            restore_id="01JE12CLEAR000000000000000",
            state="failed",
            phase="migrating",
            actor="user:owner",
            archive={},
            target={"dropped": True},
        )
        latest = migrations.discover()[-1]
        await store.journal_set_checksum(conn, latest.version, latest.checksum)
        await conn.commit()


@pytest.mark.parametrize(
    ("pool_max", "probe_timeout"),
    [(4, None), (2, 3.0)],
    ids=["pool4-probeNone", "pool2-probe3"],
)
async def test_e12c_probes_during_restore_clear_answer_restore_incomplete(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, pool_max: int, probe_timeout: float | None
) -> None:
    """Migrate, init and one gated GET answer 409 at once while restore-clear migrates."""
    await _plant_failed_final_migration(db)
    await _e12_reset_pool(db, pool_max=pool_max)
    db.registry.settings.probe_timeout = probe_timeout
    db.registry.settings.connect_timeout = 2
    app = create_app(registry=db.registry)
    base = f"/api/v1/notebooks/{db.slug}"
    outcome: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            timeout=30,
            headers={"X-GLM-Request": "1"},
        ) as client:

            async def first() -> None:
                res = await client.post(f"{base}/archive/restore-clear")
                outcome["status"] = res.status_code
                outcome["body"] = res.json()

            async with _e12_during_first_ddl(monkeypatch, first):
                async with oracledb.connect_async(**db.config.connect_args()) as watcher:
                    row = await asyncio.wait_for(
                        one(watcher, "select closed from archive_fence where singleton=1"), 2
                    )
                    assert row is not None and int(row["closed"]) == 1
                    with pytest.raises(oracledb.DatabaseError) as held:
                        await execute(watcher, "lock table archive_fence in exclusive mode nowait")
                    assert error_code(held.value) == 54

                async def call(
                    method: str, path: str, body: dict[str, str] | None
                ) -> tuple[str, int, str, float]:
                    started = time.monotonic()
                    if method == "GET":
                        res = await client.get(path)
                    else:
                        res = await client.post(path, json=body)
                    return path, res.status_code, res.text, time.monotonic() - started

                results = await asyncio.gather(
                    call("POST", f"{base}/migrate", None),
                    call("POST", f"{base}/init", {"title": "E12c", "embedding": "fake"}),
                    call("GET", f"{base}/stats", None),
                )
        assert outcome["status"] == 200, outcome
        assert outcome["body"]["cleared"] is True
        for path, status, text, elapsed in results:
            assert status == 409, (path, status, elapsed, text)
            assert "restore_incomplete" in text, (path, elapsed, text)
            assert elapsed < 2, (path, elapsed, text)
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_e12c_lent_pool_answers_503_database_error(
    db: Sandbox,
) -> None:
    """Migrate and init answer 503 when no pool session arrives within connect_timeout."""
    await _e12_reset_pool(db, pool_max=2)
    db.registry.settings.connect_timeout = 1
    db.registry.settings.readiness_ttl = 60
    assert (await db.registry.probe(db.slug)).state == "ready"
    app = create_app(registry=db.registry)
    pool = await db.registry.pool(db.slug)
    held: list[Any] = []
    try:
        for _ in range(pool.max):
            held.append(await asyncio.wait_for(pool.acquire(), 10))
        base = f"/api/v1/notebooks/{db.slug}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            timeout=10,
        ) as client:

            async def post(path: str, body: dict[str, str] | None) -> tuple[str, int, str, float]:
                started = time.monotonic()
                res = await client.post(path, json=body)
                return path, res.status_code, res.text, time.monotonic() - started

            results = await asyncio.gather(
                post(f"{base}/migrate", None),
                post(f"{base}/init", {"title": "E12c", "embedding": "fake"}),
            )
        answers = [
            (path, status, json.loads(text), elapsed) for path, status, text, elapsed in results
        ]
        for path, status, body, elapsed in answers:
            assert status == 503, (path, status, elapsed, body)
            assert body["code"] == "database_error", (path, body)
            assert body["title"] == "Database error", (path, body)
            assert body["detail"] == ("The notebook database is unavailable; try again later"), (
                answers
            )
            assert elapsed < 5, (path, elapsed)
    finally:
        for conn in held:
            await pool.release(conn)
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_status_checks_mark_before_journal(
    restoring_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    statements: list[str] = []
    original = oracledb.AsyncCursor.execute

    async def observed(
        cursor: oracledb.AsyncCursor, statement: str, *args: Any, **kwargs: Any
    ) -> Any:
        statements.append(statement.lower())
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", observed)
    async with restoring_db.connection() as conn:
        assert (await target_state(conn))["state"] == "restoring"
    assert not any("from schema_migrations" in sql for sql in statements)
