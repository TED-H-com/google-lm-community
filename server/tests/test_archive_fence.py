"""Cross-process restore fencing against sessions and model waits."""

# ruff: noqa: F811
import asyncio
import os
import sys
from pathlib import Path

import oracledb
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox, admin_args

from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db.sql import one

CHILD = r"""
import asyncio, sys
from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import one, execute, transaction

async def main():
    reg = DatabaseRegistry(Settings())
    try:
        async with reg.connection('target') as conn:
            await one(conn, 'select id from notebook')
            if sys.argv[1] == 'session':
                print('admitted', flush=True)
                await asyncio.to_thread(sys.stdin.readline)
                try:
                    async with transaction(conn):
                        await execute(conn, "update notebook set title='stale writer'")
                except Exception as exc:
                    print('refused: ' + str(exc), flush=True)
                else:
                    print('WRITTEN', flush=True)
                return
        print('admitted', flush=True)
        await asyncio.to_thread(sys.stdin.readline)  # model wait without a session
        if sys.argv[1] == 'refresh':
            await reg.probe('target', force=True)  # Refresh cannot re-admit this old operation.
        try:
            async with reg.connection('target') as conn, transaction(conn):
                if sys.argv[1] == 'ddl':
                    await execute(conn, "create table stale_writer (id number)")
                else:
                    await execute(conn, "update notebook set title='stale writer'")
        except Exception as exc:
            print('refused: ' + str(exc), flush=True)
        else:
            print('WRITTEN', flush=True)
    finally:
        await reg.close()
asyncio.run(main())
"""


@pytest.mark.parametrize("mode", ["session", "model", "ddl", "refresh"])
async def test_pre_restore_writer_cannot_land_after_drop(
    db: Sandbox, target: Sandbox, tmp_path: Path, mode: str
) -> None:
    path = tmp_path / "fence.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        CHILD,
        mode,
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 30) == b"admitted\n"
        restored = await restore_file(db.registry, target.slug, path, settings=FAST)
        assert restored["verification"]["ok"]
        out, err = await asyncio.wait_for(process.communicate(b"write\n"), 30)
        assert process.returncode == 0, err.decode()
        assert b"refused:" in out, out.decode()
        async with target.connection() as conn:
            assert await one(conn, "select title from notebook") == {"title": "測試 notebook"}
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def test_restore_waits_for_admitted_transaction_before_mark(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    path = tmp_path / "transaction.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    child = CHILD.replace(
        "await one(conn, 'select id from notebook')",
        "await execute(conn, \"update notebook set title='before restore'\")",
    ).replace(
        "await asyncio.to_thread(sys.stdin.readline)",
        "await asyncio.to_thread(sys.stdin.readline); await conn.commit()",
        1,
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child,
        "session",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    task = None
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 30) == b"admitted\n"
        task = asyncio.create_task(
            restore_file(
                db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
            )
        )
        async with oracledb.connect_async(**admin_args()) as admin:
            async with asyncio.timeout(10):
                while True:
                    row = await one(
                        admin,
                        "select count(*) n from v$session where username=:u "
                        "and event='enq: TM - contention' and state='WAITING'",
                        {"u": target.config.user},
                    )
                    if row and row["n"]:
                        break
                    await asyncio.sleep(0.02)
        assert not task.done()
        out, err = await asyncio.wait_for(process.communicate(b"commit\n"), 30)
        assert process.returncode == 0, err.decode()
        # The old operation can race the mark after committing, but cannot write after drop.
        assert out
        assert (await task)["verification"]["ok"]
        async with target.connection() as conn:
            assert await one(conn, "select title from notebook") == {"title": "測試 notebook"}
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
