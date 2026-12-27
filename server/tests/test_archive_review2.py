"""Deterministic regressions for portable archives review round 2."""
# ruff: noqa: F811

import asyncio
from pathlib import Path

import oracledb
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox, admin_args

from glm.archive import restore
from glm.archive.errors import RestoreFailed
from glm.archive.export import export_file
from glm.db.sql import execute, one
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings
from glm.store import archive as store


async def test_failure_during_blocked_heartbeat_records_failed(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "failure.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    start_renewal = asyncio.Event()
    released = asyncio.Event()
    async with oracledb.connect_async(**target.config.connect_args()) as blocker:

        async def renewal(beat: restore._Beat, interval: float) -> None:
            await start_renewal.wait()
            try:
                await beat(force=True)
            finally:
                await blocker.rollback()
                released.set()

        monkeypatch.setattr(restore._Beat, "renew", renewal)

        async def fail(table: str, done: int) -> None:
            if done != 1:
                return
            await execute(blocker, "select singleton from archive_restore for update")
            start_renewal.set()
            # Confirm a real Oracle wait, not just that Python scheduled renewal.
            async with oracledb.connect_async(**admin_args()) as admin:
                async with asyncio.timeout(10):
                    while True:
                        waiting = await one(
                            admin,
                            "select count(*) n from v$session where username=:name "
                            "and event='enq: TX - row lock contention' and state='WAITING'",
                            {"name": target.config.user},
                        )
                        if waiting and waiting["n"]:
                            break
                        await asyncio.sleep(0.02)
            raise RuntimeError("failure while heartbeat waits in Oracle")

        with pytest.raises(RestoreFailed, match="stopped"):
            await restore.restore_file(
                db.registry, target.slug, path, settings=FAST, after_table=fail
            )
        assert released.is_set()
    async with target.connection() as conn:
        mark = await store.restore_mark(conn)
    assert mark is not None
    assert mark["state"] == "failed", mark
    assert "failure while heartbeat waits" not in mark["error"]
    assert "failure while heartbeat waits" in caplog.text


async def test_failure_recording_error_is_reported_to_owner(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def no_renewal(beat: restore._Beat, interval: float) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(restore._Beat, "renew", no_renewal)
    path = tmp_path / "missing-mark.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)

    async def fail(table: str, done: int) -> None:
        if done == 1:
            async with target.connection() as conn:
                # This DDL injects the missing-table fault; its latency is not under test.
                # Match migration DDL's budget when shared-host checkpoints delay it.
                with call_limit(conn, OpsSettings().migration_call_seconds):
                    await execute(conn, "drop table archive_restore purge")
            raise RuntimeError("original restore failure")

    with pytest.raises(RestoreFailed, match="failed state could not be recorded") as error:
        await restore.restore_file(db.registry, target.slug, path, settings=FAST, after_table=fail)
    assert "original restore failure" not in str(error.value)
    assert "ORA-00942" not in str(error.value)
    assert "original restore failure" in caplog.text
    assert "ORA-00942" in caplog.text
