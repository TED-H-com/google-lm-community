"""Kill a real importer at each destructive boundary and recover through public operations."""
# ruff: noqa: F811

import asyncio
import os
import sys
from pathlib import Path

import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox
from test_archive_schema import migration_dir

from glm.archive.export import export_file
from glm.archive.restore import clear_restore_mark, restore_file
from glm.db import migrations
from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate
from glm.store import archive as store
from glm.store import sources

DRIVER = """
import asyncio, importlib, sys, os
from pathlib import Path
from glm.archive.settings import ArchiveSettings
from glm.db.registry import DatabaseRegistry
from glm.db import migrations
from glm.store import archive as store
if os.getenv("GLM_ARCHIVE_TEST_SESSIONS"):
    from archive_sessions import install
    install()
r = importlib.import_module("glm.archive.restore")
phase, signal, archive, directory = sys.argv[1:]
async def pause():
    Path(signal).write_text(phase)
    await asyncio.sleep(300)
def wrap(module, name):
    original = getattr(module, name)
    async def held(*args, **kwargs):
        await pause()
        return await original(*args, **kwargs)
    setattr(module, name, held)
if phase == "dropping":
    original = store.execute
    async def execute(conn, sql, *args, **kwargs):
        result = await original(conn, sql, *args, **kwargs)
        if sql.lower().startswith("drop table"):
            await pause()
        return result
    store.execute = execute
elif phase == "checking": wrap(store, "search_checks")
elif phase == "verifying": wrap(r, "_verify_tables")
elif phase == "finishing": wrap(store, "requeue_running_jobs")
elif phase == "migrating":
    original = migrations.migrate
    async def migrate(*args, **kwargs):
        if kwargs.get("versions") is None:
            await pause()
        return await original(*args, **kwargs)
    migrations.migrate = migrate
def progress(event):
    if phase == "preparing" and event.get("phase") == "preparing":
        # The mark is committed; no object has been dropped at this callback.
        Path(signal).write_text(phase)
        import time
        time.sleep(300)
async def after_table(table, done):
    if phase == "loading": await pause()
async def main():
    registry = DatabaseRegistry()
    try:
        await r.restore_file(registry, "target", Path(archive),
            settings=ArchiveSettings(settle_seconds=0), migrations_dir=Path(directory),
            progress=progress, after_table=after_table)
    finally: await registry.close()
asyncio.run(main())
"""


@pytest.mark.parametrize(
    "phase", ["preparing", "dropping", "loading", "checking", "verifying", "finishing", "migrating"]
)
async def test_hard_kill_and_recover_each_phase(
    db: Sandbox, target: Sandbox, tmp_path: Path, phase: str
) -> None:
    directory = migration_dir(
        tmp_path,
        "future",
        {"999_test_forward.sql": "create table archive_test_forward (id number)"},
    )
    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep 😀𠮷"))
    async with target.connection() as conn:
        await migrations.migrate(conn, directory)
    archive = tmp_path / "source.glma"
    await export_file(db.registry, db.slug, archive, settings=FAST, without_credentials=True)
    driver = tmp_path / "kill_importer.py"
    driver.write_text(DRIVER)
    signal = tmp_path / "phase"
    log_path = tmp_path / "importer.log"
    with log_path.open("w") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(driver),
            phase,
            str(signal),
            str(archive),
            str(directory),
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        try:
            async with asyncio.timeout(90):
                while not signal.exists():
                    assert process.returncode is None, log_path.read_text()
                    await asyncio.sleep(0.05)
            process.kill()
            await asyncio.wait_for(process.wait(), 10)
            from archive_sessions import record

            record("child_exited", child_pid=process.pid, returncode=process.returncode)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    assert (await db.registry.probe(target.slug, force=True)).state != "ready"
    async with target.connection() as conn:
        mark = await store.restore_mark(conn)
        assert mark is not None
        if phase == "preparing":
            assert not mark["target"]["dropped"]
            assert await one(conn, "select title from notebook") == {"title": "還原目標 target"}
        if phase == "migrating":
            from glm.archive.errors import RestoreRunning

            with pytest.raises(RestoreRunning, match="still running"):
                await migrations.migrate(conn, directory)
            # The process above is dead. Expire its lease without a wall-clock sleep.
            await execute(
                conn, "update archive_restore set updated_at=systimestamp-interval '2' minute"
            )
            await conn.commit()
            # Finish with the *normal* migrations, then explicitly clear the intact mark.
            assert await migrations.migrate(conn, directory) == [999]
    if phase in {"preparing", "migrating"}:
        cleared = await clear_restore_mark(
            db.registry, target.slug, settings=FAST, migrations_dir=directory
        )
        assert cleared["cleared"]
        assert (await db.registry.probe(target.slug, force=True)).state == "ready"
    if phase != "migrating":
        restored = await restore_file(
            db.registry, target.slug, archive, settings=FAST, migrations_dir=directory
        )
        assert restored["verification"]["ok"]
    async with target.connection() as conn:
        assert await store.restore_mark(conn) is None
        assert await one(conn, "select title from sources") == {"title": "Keep 😀𠮷"}
    print("KILL_RECOVERY", phase, "ready; mark cleared; source intact", flush=True)
