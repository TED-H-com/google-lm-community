"""Exercise the production upgrade through the registry, including its auxiliary session."""

import asyncio
import os
import shutil
from pathlib import Path

import httpx
import oracledb
import pytest
from archive_support import FAST
from conftest import Sandbox

from glm.api.app import create_app
from glm.archive.errors import NotPrepared, RestoreRunning
from glm.archive.export import export_file
from glm.archive.fence import operation
from glm.archive.restore import restore_file, target_state
from glm.db import migrations
from glm.db.sql import Connection, execute, one
from glm.dto import ChunkInput, new_id
from glm.embed import FakeEmbedder
from glm.store import (
    archive,
    archive_fence,
    archive_links,
    blobs,
    ingestion,
    jobs,
    notebook,
    sources,
    vectors,
)

# git ls-tree --name-only 16907de server/migrations/ (these files are immutable).
LEGACY = {
    "001_core.sql",
    "010_ingestion.sql",
    "012_retention.sql",
    "013_retention_identity.sql",
    "014_ocr_checkpoints.sql",
    "020_answers.sql",
    "030_joplin.sql",
    "040_mcp_threads.sql",
    "045_channels.sql",
    "046_channel_selection.sql",
    "047_channel_reconcile.sql",
    "050_learning.sql",
    "051_learn_review1.sql",
    "052_learn_takeover.sql",
    "060_pages.sql",
    "065_studio.sql",
    "066_studio_indexes.sql",
    "067_studio_archive_credentials.sql",
    "070_notes_attachments.sql",
    "090_archive.sql",
    "091_archive_fence.sql",
    "093_operations.sql",
    "094_foreign_key_indexes.sql",
}
PENDING = [15, 16, 17, 22, 31, 48, 53, 92, 95, 100, 101, 102]


@pytest.mark.parametrize("upgrade", [False, True], ids=["fresh", "from-101"])
async def test_read_audit_surface(raw_db: Sandbox, upgrade: bool) -> None:
    async with raw_db.connection() as conn:
        if upgrade:
            assert (await migrations.migrate(conn, versions=set(range(102))))[-1] == 101
        applied = await migrations.migrate(conn)
        assert 102 in applied
        if upgrade:
            assert applied == [102]
        # Replay the DDL itself to simulate a crash before journalling the step.
        migration = next(m for m in migrations.discover() if m.version == 102)
        for sql in migration.statements:
            await execute(conn, sql)
        assert await one(
            conn,
            """select nullable from user_tab_columns
            where table_name='READ_AUDIT' and column_name='SURFACE'""",
        ) == {"nullable": "N"}
        for surface in ("mcp_named", "mcp_global", "mcp_stdio", "ctx"):
            await execute(
                conn,
                """insert into read_audit
                (id, principal, surface, operation, source_ids, source_count, outcome)
                values (:id, 'owner', :surface, 'test', json('[]'), 0, 'ok')""",
                {"id": new_id(), "surface": surface},
            )
        with pytest.raises(oracledb.IntegrityError, match="READ_AUDIT_SURFACE_CK"):
            await execute(conn, "update read_audit set surface='bad'")


async def _cli(db: Sandbox, pending: list[int]) -> None:
    server = Path(__file__).parents[1]
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "--directory",
        str(server),
        "run",
        "--no-sync",
        "glm",
        "db",
        "migrate",
        "--all",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), 90)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == 0, output.decode()
    report = "migrated " + ",".join(f"{v:03d}" for v in pending) if pending else "up to date"
    assert f"{db.slug}: {report}" in output.decode()


async def _api(db: Sandbox, pending: list[int]) -> None:
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(f"/api/v1/notebooks/{db.slug}/migrate")
            assert response.status_code == 200, response.text
            assert response.json() == {"applied": pending}
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


@pytest.mark.parametrize("serving", [False, True])
@pytest.mark.parametrize("entry", ["cli", "api"])
async def test_upgrade_16907de(raw_db: Sandbox, entry: str, serving: bool) -> None:
    db = raw_db
    run = _cli if entry == "cli" else _api
    versions = {m.version for m in migrations.discover() if m.name in LEGACY}
    data = "升級前的資料".encode()
    async with db.connection() as conn:
        assert await migrations.migrate(conn, versions=versions) == sorted(versions)
        assert {r["name"] for r in await archive.journal(conn)} == LEGACY
        book = await notebook.create(conn, "研究")
        blob = await blobs.put(conn, data)
        await conn.commit()

    async with db.connection() as reader:
        if serving:
            await execute(reader, "lock table archive_fence in share mode")
        task = asyncio.create_task(run(db, PENDING))
        if serving:
            await asyncio.sleep(2)
            await reader.rollback()
        await task
    await run(db, [])
    async with db.connection() as conn:
        assert [r["version"] for r in await archive.journal(conn)] == sorted(
            versions | set(PENDING)
        )
        assert await notebook.get(conn) == book
        assert await blobs.get(conn, blob.sha256) == data


@pytest.mark.parametrize("case", ["complete", "missing", "different"])
async def test_restore_16907de_vectors(raw_db: Sandbox, tmp_path: Path, case: str) -> None:
    """Back up before the upgrade, then restore into the upgraded notebook."""
    db = raw_db
    legacy = tmp_path / "16907de"
    legacy.mkdir()
    for name in LEGACY:
        shutil.copy(migrations.default_directory() / name, legacy)
    embedder = FakeEmbedder()
    text = "A November passage"
    async with db.connection() as conn:
        await migrations.migrate(conn, legacy)
        await notebook.create(conn, "研究")
        model = "old-model" if case == "different" else embedder.model
        original = await vectors.create_set(conn, embedder.provider, model, embedder.dims)
        # sources.create reads publisher tables that did not exist in November.
        source_id = new_id()
        await execute(conn, "insert into sources(id,kind) values(:id,'note')", {"id": source_id})
        await sources.add_version(
            conn,
            source_id,
            text,
            [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
            embeddings=None if case == "missing" else await embedder.embed_documents([text]),
        )
        if case == "different":
            await execute(
                conn,
                """insert into knowledge_gaps(id,question,last_asked_at)
                values(:id,:question,systimestamp)""",
                {"id": new_id(), "question": "Which model?"},
            )
        await conn.commit()

    path = tmp_path / "november.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=legacy)
    async with db.connection() as conn:
        assert await migrations.migrate(conn) == PENDING
        if case == "different":
            await execute(conn, "update embedding_sets set model=:model", {"model": embedder.model})
            await conn.commit()

    result = await restore_file(
        db.registry, db.slug, path, settings=FAST, replace=True, confirm=db.slug
    )
    assert result["verification"]["ok"]
    assert result["migrations_applied_after_load"] == PENDING
    async with db.connection() as conn:
        active = await vectors.active(conn)
        assert active.model == embedder.model
        assert await ingestion.embedding_progress(conn, active.id) == (int(case == "complete"), 1)
        if case == "different":
            assert active.id != original.id
            assert await one(
                conn, "select embedding_set_id from knowledge_gaps where embedding is not null"
            ) == {"embedding_set_id": active.id}
        else:
            assert active.id == original.id
        history = await jobs.list_jobs(conn)
        assert history.next_cursor is None
        rebuilds = [job for job in history.items if job.kind == "notebook.reembed"]
        if case == "complete":
            assert result["reembedding"] is None and not rebuilds
        else:
            assert len(rebuilds) == 1
            assert rebuilds[0].state == "queued"
            assert rebuilds[0].payload == {"embedding": embedder.provider}
            assert result["reembedding"] == {"job_id": rebuilds[0].id}


async def test_later_fence_ddl_and_dml(db: Sandbox, tmp_path: Path) -> None:
    (tmp_path / "901_extend.sql").write_text("alter table ArCHive_Fence add (revision number);")
    (tmp_path / "902_update.sql").write_text("update ARCHIVE_FENCE set revision=7;")
    async with db.connection() as conn:
        assert await migrations.migrate(conn, tmp_path) == [901, 902]
        assert await one(conn, "select revision from archive_fence") == {"revision": 7}
        assert await migrations.migrate(conn, tmp_path) == []


async def test_restore_during_fence_statement(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "saved.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    async with db.connection() as conn:
        saved = await notebook.get(conn)
        await execute(conn, "update notebook set title='after backup'")
        await conn.commit()

    statement = (
        "comment on table ARCHIVE_FENCE is 'glm:archive=exclude - persistent restore write fence'"
    )
    (tmp_path / "901_touch.sql").write_text(statement)
    real_execute = migrations.execute
    claimed = asyncio.Event()
    restore: asyncio.Task | None = None

    def progress(event: dict) -> None:
        if event.get("phase") == "preparing":
            claimed.set()

    async def during_statement(conn: Connection, sql: str, binds=None) -> int:
        nonlocal restore
        result = await real_execute(conn, sql, binds)
        if sql == statement:
            # Check Oracle's sentinel independently of this process's migration budget.
            async with oracledb.connect_async(**db.config.connect_args()) as observer:
                with pytest.raises(oracledb.DatabaseError, match="ORA-00054"):
                    await one(
                        observer,
                        "select step from schema_migration_steps where version=0 and step=0 "
                        "for update nowait",
                    )
            async with db.connection() as contender:
                with pytest.raises(migrations.MigrationRunning, match="try again"):
                    await asyncio.wait_for(migrations.migrate(contender, tmp_path), 2)
            restore = asyncio.create_task(
                restore_file(
                    db.registry,
                    db.slug,
                    path,
                    settings=FAST,
                    replace=True,
                    confirm=db.slug,
                    progress=progress,
                )
            )
            await asyncio.wait_for(claimed.wait(), 20)
        return result

    monkeypatch.setattr(migrations, "execute", during_statement)
    try:
        async with db.connection() as conn:
            with pytest.raises(oracledb.DatabaseError, match="restore invalidated this operation"):
                await migrations.migrate(conn, tmp_path)
    finally:
        if restore is not None:
            result = await asyncio.wait_for(restore, 120)
            assert result["verification"]["ok"]
    assert claimed.is_set()
    with operation():
        async with db.connection() as conn:
            assert await archive.restore_mark(conn) is None
            # Import adds the notebook's origin for resolving links in restored notes.
            assert saved is not None
            origins = await archive_links.origins(conn)
            assert len(origins) == 1 and origins[0]["slug"] == db.slug
            assert origins[0]["imported_at"]
            saved.settings[archive_links.KEY] = origins
            assert await notebook.get(conn) == saved
            assert [r["version"] for r in await archive.journal(conn)] == [
                m.version for m in migrations.discover()
            ]


@pytest.mark.parametrize(
    "holder", ["lock table notebook in share mode", "update notebook set title=title"]
)
async def test_ddl_lock_timeout_is_bounded_and_retry_skips_recorded_step(
    db: Sandbox,
    tmp_path: Path,
    holder: str,
) -> None:
    (tmp_path / "901_wait.sql").write_text(
        "insert into wait_test values (1);\n-- statement\n"
        "alter table notebook add (upgrade_probe number);"
    )
    check_timeout = "select value from v$parameter where name='ddl_lock_timeout'"
    async with db.connection() as conn, db.connection() as writer:
        await execute(conn, "create table wait_test (id number primary key)")
        await execute(writer, holder)
        started = asyncio.get_running_loop().time()
        with pytest.raises(migrations.MigrationRunning, match="try again"):
            await asyncio.wait_for(migrations.migrate(conn, tmp_path), 55)
        assert asyncio.get_running_loop().time() - started >= 29
        assert await one(conn, check_timeout) == {"value": "0"}
        await writer.rollback()
        assert await migrations.migrate(conn, tmp_path) == [901]
        assert await one(conn, check_timeout) == {"value": "0"}
        assert await one(conn, "select count(*) n from wait_test") == {"n": 1}


async def test_recover_final_migration_altering_closed_fence(db: Sandbox, tmp_path: Path) -> None:
    (tmp_path / "901_extend.sql").write_text("alter table archive_fence add (revision number);")
    async with db.connection() as conn:
        assert await archive.set_mark(
            conn,
            restore_id="01JE12CLEAR000000000000000",
            state="failed",
            phase="migrating",
            actor="user:owner",
            archive={},
            target={"dropped": True},
        )
        await conn.commit()
        assert await migrations.migrate(conn, tmp_path) == [901]
        assert await one(conn, "select closed,revision from archive_fence") == {
            "closed": 1,
            "revision": None,
        }


async def test_restore_and_normal_migration_exclude_each_other(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    statement = "create table admission_probe (id number)"
    (tmp_path / "901_probe.sql").write_text(statement)
    real_execute = migrations.execute
    attempted = False

    async def during_ddl(conn: Connection, sql: str, binds=None) -> int:
        nonlocal attempted
        result = await real_execute(conn, sql, binds)
        if sql == statement:
            async with db.connection() as importer:
                with pytest.raises(NotPrepared, match="Another session"):
                    await target_state(importer, for_restore=True)
                attempted = True
        return result

    monkeypatch.setattr(migrations, "execute", during_ddl)
    async with db.connection() as conn:
        assert await migrations.migrate(conn, tmp_path) == [901]
        assert attempted
        assert await archive.set_mark(
            conn,
            restore_id="01JE12CLEAR000000000000000",
            state="restoring",
            phase="preparing",
            actor="user:owner",
            archive={},
            target={"dropped": False},
        )
        with pytest.raises(oracledb.DatabaseError, match="restore invalidated this operation"):
            await migrations.migrate(conn, tmp_path)


@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize("use_deadline", [False, True])
async def test_interrupt_ddl_wait_releases_migration_lock(
    raw_db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bootstrap: bool,
    use_deadline: bool,
) -> None:
    statement = "alter table waiting add (cancel_probe number)"
    (tmp_path / "901_wait.sql").write_text(statement)
    started = asyncio.Event()
    real_execute = migrations.execute

    async def signal_wait(conn: Connection, sql: str, binds=None) -> int:
        if sql == statement:
            started.set()
        return await real_execute(conn, sql, binds)

    async with oracledb.connect_async(**raw_db.config.connect_args()) as holder:
        await execute(holder, "create table waiting (id number)")
        await execute(holder, "lock table waiting in share mode")
        monkeypatch.setattr(migrations, "execute", signal_wait)
        async with raw_db.connection() as conn:
            if not bootstrap:
                await migrations.migrate(conn)
            task = asyncio.create_task(migrations.migrate(conn, tmp_path))
            try:
                await asyncio.wait_for(started.wait(), 15)
                if use_deadline:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(task, 0.3)
                else:
                    await asyncio.sleep(0.3)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert getattr(conn, "tainted", False)
        await holder.rollback()
        # A new session must be able to take both the slot and the Oracle sentinel.
        async with raw_db.connection() as retry:
            assert await asyncio.wait_for(migrations.migrate(retry, tmp_path), 15) == [901]


async def _claim_restore(conn: Connection, *, failed: bool = False) -> None:
    assert await archive.set_mark(
        conn,
        restore_id="01JE12CLEAR000000000000000" if failed else "01JE12CLAIM000000000000000",
        state="failed" if failed else "restoring",
        phase="migrating" if failed else "preparing",
        actor="user:owner",
        archive={},
        target={"dropped": True},
    )


@pytest.mark.parametrize("mode", ["dml", "ddl", "recover"])
async def test_restore_wins_before_fence_statement(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    statement = (
        "alter table archive_fence add (unexpected_column number)"
        if mode == "ddl"
        else "update archive_fence set closed=0 where singleton=1"
    )
    (tmp_path / "901_touch.sql").write_text(statement)
    real_execute = migrations.execute
    attempted = False

    async with db.connection() as importer, db.connection() as conn:
        if mode == "recover":
            await _claim_restore(importer, failed=True)

        async def restore_first(session: Connection, sql: str, binds=None) -> int:
            nonlocal attempted
            result = await real_execute(session, sql, binds)
            if sql == "rollback to before_fence":
                await target_state(importer, for_restore=True)
                await _claim_restore(importer)
                assert await one(importer, "select closed from archive_fence") == {"closed": 1}
            if sql == statement:
                attempted = True
            return result

        monkeypatch.setattr(migrations, "execute", restore_first)
        if mode == "recover":
            with pytest.raises(RestoreRunning):
                await migrations.migrate(conn, tmp_path)
        else:
            with pytest.raises(oracledb.DatabaseError, match="ORA-20091"):
                await migrations.migrate(conn, tmp_path)
        assert await one(importer, "select closed from archive_fence") == {"closed": 1}
        assert not await one(
            importer,
            "select 1 from user_tab_columns where table_name='ARCHIVE_FENCE' "
            "and column_name='UNEXPECTED_COLUMN'",
        )
        assert not attempted
        assert not await one(importer, "select 1 from schema_migration_steps where version=901")


async def test_fence_dml_wins_before_restore(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    statement = "update archive_fence set restore_id='01JE12CLEAR000000000000000'"
    (tmp_path / "901_touch.sql").write_text(statement)
    real_execute = migrations.execute
    blocked = False

    async with db.connection() as importer, db.connection() as conn:

        async def statement_first(session: Connection, sql: str, binds=None) -> int:
            nonlocal blocked
            result = await real_execute(session, sql, binds)
            if sql == statement:
                with pytest.raises(NotPrepared, match="Another session"):
                    await archive_fence.exclusive(importer, nowait=True)
                blocked = True
                assert await archive_fence.restore_id(importer) is None
            return result

        monkeypatch.setattr(migrations, "execute", statement_first)
        assert await migrations.migrate(conn, tmp_path) == [901]
        assert blocked
        assert await archive_fence.restore_id(importer) == "01JE12CLEAR000000000000000"
        assert await one(importer, "select step from schema_migration_steps where version=901") == {
            "step": 0
        }
        await _claim_restore(importer)
        assert await one(importer, "select closed from archive_fence") == {"closed": 1}


async def test_invalidated_fence_dml_rolls_back_before_step_commit(
    db: Sandbox, tmp_path: Path
) -> None:
    (tmp_path / "901_touch.sql").write_text(
        "update archive_fence set generation=rawtohex(sys_guid())"
    )
    async with db.connection() as conn:
        original = await archive_fence.generation(conn)
        with pytest.raises(oracledb.DatabaseError, match="ORA-20091"):
            await migrations.migrate(conn, tmp_path)
        assert await archive_fence.generation(conn) == original
        assert not await one(conn, "select 1 from schema_migration_steps where version=901")


async def test_writer_wait_targets(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = [
        ("alter table notebook add (x number)", "NOTEBOOK"),
        ("ALTER TABLE IF EXISTS notebook ADD (x number)", "NOTEBOOK"),
        ("alter table if not exists notebook add (x number)", "NOTEBOOK"),
        (
            "begin execute immediate 'alter table if exists waiting_2 add (x number)'; end;",
            "WAITING_2",
        ),
        (
            "begin execute immediate q'[alter table IF NOT EXISTS waiting_2 add (x number)]'; end;",
            "WAITING_2",
        ),
        ("comment on table notebook is 'alter table ignored'", None),
    ]
    locks: list[str] = []

    async def observe_lock(conn: Connection, sql: str, binds=None) -> int:
        locks.append(sql)
        return await execute(conn, sql, binds)

    monkeypatch.setattr(migrations, "execute", observe_lock)
    async with db.connection() as conn:
        for statement, _ in cases:
            await migrations._wait_for_writers(conn, statement)
        assert locks == [
            f"lock table {table} in share mode wait {migrations.DDL_LOCK_SECONDS}"
            for _, table in cases
            if table
        ]
