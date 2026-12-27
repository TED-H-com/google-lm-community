"""Lease failures at the driver statement, with a controlled monotonic clock."""
# ruff: noqa: F811

import asyncio
from pathlib import Path
from types import SimpleNamespace

import oracledb
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox

from glm.archive import restore
from glm.archive.errors import RestoreFailed, RestoreRunning
from glm.archive.export import export_file
from glm.db.sql import execute
from glm.store import archive as store


@pytest.mark.parametrize("fault", ["once", "lost", "reconnect", "always", "owner"])
async def test_restore_heartbeat_recovery(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "heartbeat.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    now = 1000.0
    monkeypatch.setattr(restore, "time", SimpleNamespace(monotonic=lambda: now))
    settings = FAST.model_copy(update={"running_seconds": 60})
    ready, resume, renewed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    beats = []
    original_renew = restore._Beat.renew

    async def controlled_renew(beat, interval):
        beats.append(beat)
        await ready.wait()
        # Exercise the real renewal loop, replacing only its interval wait below.
        await original_renew(beat, interval)

    # A module-local asyncio facade leaves driver/event-loop clocks and sleeps untouched.
    async def interval_wait(seconds):
        nonlocal now
        if seconds == 5:
            now += 5
        else:
            await asyncio.sleep(seconds)

    monkeypatch.setattr(
        restore,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "sleep": interval_wait}),
    )
    monkeypatch.setattr(restore._Beat, "renew", controlled_renew)
    driver_execute = oracledb.AsyncCursor.execute
    failed_sessions = []
    recovered = []
    armed = False
    reconnect_failure = False
    reconnects = 0
    pool = await target.registry.pool(target.slug)
    connect = pool._connect

    async def replacement():
        nonlocal reconnect_failure, reconnects, now
        if reconnect_failure:
            reconnect_failure = False
            reconnects += 1
            now += 10
            raise oracledb.OperationalError(SimpleNamespace(full_code="DPY-6005"))
        return await connect()

    monkeypatch.setattr(pool, "_connect", replacement)

    async def statement(cursor, sql, parameters=None, **kwargs):
        nonlocal now, armed, reconnect_failure
        if armed and sql.startswith("update ARCHIVE_RESTORE") and "progress" in (parameters or {}):
            if not failed_sessions or fault == "always":
                failed_sessions.append(cursor.connection)
                now += 10  # Exactly one call budget elapses; no sleep or scheduling race.
                code = "DPY-4011" if fault in {"lost", "reconnect"} else "DPY-4024"
                reconnect_failure = fault == "reconnect"
                raise oracledb.OperationalError(
                    SimpleNamespace(full_code=code, __str__=lambda: code)
                )
            assert cursor.connection not in failed_sessions
            recovered.append(cursor.connection)
            armed = False
        return await driver_execute(cursor, sql, parameters, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", statement)

    async def after_table(table, done):
        nonlocal armed
        if done != 1:
            return
        beat = beats[0]
        async with target.connection() as conn:
            before = await store.restore_mark(conn)
            assert before is not None
            if fault == "owner":
                await execute(conn, "update archive_restore set restore_id='other'")
                await conn.commit()
        if fault == "owner":
            with pytest.raises(RestoreRunning, match="took ownership"):
                await beat(force=True)
            raise RestoreRunning("Another restore took ownership of this notebook")
        # A real competing importer cannot take the still-live mark, including after failure.
        armed = True
        await beat(force=True)
        assert failed_sessions
        if fault != "reconnect":
            with pytest.raises(RestoreRunning):
                await restore.restore_file(db.registry, target.slug, path, settings=settings)
        ready.set()
        if fault == "always":
            try:
                await resume.wait()  # Only _leased's failing renewal can cancel this operation.
            finally:
                assert now - beat.success == 40 < settings.running_seconds
        else:
            await renewed.wait()
            async with target.connection() as conn:
                later = await store.restore_mark(conn)
            assert later is not None and later["updated_at"] > before["updated_at"]
            assert beat.success > 1000
            # Prevent the controlled scheduler from advancing virtual time indefinitely.
            ready.clear()

    # After the one successful recovery, park subsequent interval waits until teardown.
    real_wait = interval_wait

    async def wait(seconds):
        if recovered and not armed:
            renewed.set()  # The previous renewal has committed and reached the next interval.
            await resume.wait()
        await real_wait(seconds)

    restore.asyncio.sleep = wait
    if fault in {"always", "owner"}:
        with pytest.raises(RestoreFailed, match="stopped"):
            await restore.restore_file(
                db.registry, target.slug, path, settings=settings, after_table=after_table
            )
        async with target.connection() as conn:
            mark = await store.restore_mark(conn)
        assert mark is not None
        if fault == "always":
            assert mark["state"] == "failed"
            assert "DPY-4024" not in mark["error"]
            assert "DPY-4024" in caplog.text
        else:
            assert mark["restore_id"] == "other"
    else:
        result = await restore.restore_file(
            db.registry, target.slug, path, settings=settings, after_table=after_table
        )
        assert result["verification"]["ok"]
        assert len(failed_sessions) == 1 and recovered
        assert reconnects == (1 if fault == "reconnect" else 0)
