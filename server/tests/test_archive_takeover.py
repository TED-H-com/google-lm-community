"""Regressions found by independently reviewing archive round 1."""
# ruff: noqa: F811

import asyncio
import hashlib
import io
import json
import os
import zlib
from pathlib import Path

import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox

from glm.archive import backup
from glm.archive.container import FORMAT, FORMAT_VERSION, ArchiveWriter, read_all
from glm.archive.errors import ArchiveDamaged, ArchiveTooLarge
from glm.archive.export import export_file, export_stream
from glm.archive.restore import restore_file
from glm.db import migrations
from glm.db.sql import execute, one, transaction
from glm.store import archive as store
from glm.store import blobs


@pytest.mark.parametrize(
    "fields",
    [
        {"notebook": None},
        {"software": None},
        {"schema_version": "ninety"},
        {"embedding_sets": [{"table_name": "CHUNK_VEC_X", "dims": 384, "active": True}]},
        {"snapshot": {"scn": []}},
    ],
)
def test_hostile_metadata_is_rejected_by_verification(fields: dict) -> None:
    writer = ArchiveWriter()
    writer.header({"format": FORMAT, "format_version": FORMAT_VERSION, "tables": [], **fields})
    writer.finish({})
    with pytest.raises(ArchiveDamaged):
        read_all(io.BytesIO(writer.take()))


def test_streamed_clob_is_validated_even_when_skipped() -> None:
    from glm.archive.codec import STREAMED

    writer = ArchiveWriter()
    writer.header(
        {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "tables": [{"name": "A", "columns": [{"name": "C", "kind": "clob"}]}],
        }
    )
    writer.begin_table("A", ["clob"])
    writer.row([STREAMED])
    writer.lob_chunk(b"\xffinvalid UTF-8")
    writer.lob_end()
    writer.end_table()
    writer.finish({})
    with pytest.raises(ArchiveDamaged):
        read_all(io.BytesIO(writer.take()))


def test_spool_sweep_preserves_another_manager_in_this_process(tmp_path: Path) -> None:
    live = tmp_path / f"copy-test-{os.getpid()}-abcdef.glma"
    live.write_bytes(b"another live manager's archive")
    assert backup.sweep_spool(tmp_path) == 0
    assert live.exists()


async def test_export_is_audited_before_first_byte(db: Sandbox) -> None:
    stream = export_stream(db.registry, db.slug, settings=FAST, without_credentials=True)
    try:
        assert await anext(stream)
        async with db.connection() as conn:
            started = await one(
                conn, "select detail from audit_log where action='archive.export_started'"
            )
        assert started is not None
        assert started["detail"]["export_id"]
    finally:
        await stream.aclose()


async def test_large_lob_survives_frequent_heartbeats(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("glm.archive.restore.HEARTBEAT_SECONDS", 0)
    async with db.connection() as conn, transaction(conn):
        await blobs.put(conn, b"x" * (3 * 1024**2), "application/octet-stream")
    path = tmp_path / "lob.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]


async def test_live_restore_renews_lease_during_migration(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "lease.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    entered, release = asyncio.Event(), asyncio.Event()
    migrate = migrations.migrate

    async def paused(*args, **kwargs):
        entered.set()
        await release.wait()
        return await migrate(*args, **kwargs)

    monkeypatch.setattr(migrations, "migrate", paused)
    # A nine-second window renews every three seconds with a three-second call bound, which a
    # busy machine meets; a two-second window gave each renewal 0.67 s and failed under load.
    window = 9
    settings = FAST.model_copy(update={"running_seconds": window})
    work = asyncio.create_task(restore_file(db.registry, target.slug, path, settings=settings))
    try:
        await asyncio.wait_for(entered.wait(), 60)
        # Longer than the window: without renewal during migration the mark would look abandoned.
        await asyncio.sleep(window + 2)
        async with target.connection() as conn:
            mark = await store.restore_mark(conn)
        assert mark is not None and mark["age_seconds"] < window, mark
        from glm.archive.errors import RestoreRunning

        with pytest.raises(RestoreRunning):
            await restore_file(db.registry, target.slug, path, settings=settings)
    finally:
        release.set()
        await work


async def test_copy_enforces_spool_limit_while_writing(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    async with db.connection() as conn, transaction(conn):
        await blobs.put(conn, os.urandom(2 * 1024**2), "application/octet-stream")
    settings = FAST.model_copy(update={"max_spool_bytes": 1024**2})
    spool = tmp_path / "spool"
    with pytest.raises(ArchiveTooLarge):
        await backup.copy(db.registry, db.slug, target.slug, spool_dir=spool, settings=settings)
    assert not list(spool.glob("*.glma"))
    async with target.connection() as conn:
        assert await store.restore_mark(conn) is None
        assert await one(conn, "select title from notebook") == {"title": "還原目標 target"}


def test_older_archive_can_have_gaps_below_highest_migration(tmp_path: Path) -> None:
    from test_archive_schema import migration_dir

    from glm.archive.restore import compatible

    archive = {
        "migrations": [
            {"version": m.version, "name": m.name, "checksum": m.checksum}
            for m in migrations.discover()
        ],
        "tables": [],
    }
    directory = migration_dir(
        tmp_path, "later", {"089_later_feature.sql": "create table later_feature (id number)"}
    )
    assert compatible(archive, directory) == {m.version for m in migrations.discover()}


@pytest.mark.parametrize("failure", ["snapshot", "timeout"])
async def test_export_driver_failure_releases_session_and_audits(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import oracledb

    from glm.archive.errors import SnapshotTooOld
    from glm.db.sql import execute

    original = store.read_table

    async def broken(conn, *args, **kwargs):
        # Snapshot probes stop before any bytes are delivered. Inject during data delivery.
        auditing = await one(
            conn, "select 1 n from audit_log where action='archive.export_started'"
        )
        if auditing and failure == "snapshot":
            await execute(
                conn, "declare e exception; pragma exception_init(e,-1555); begin raise e; end;"
            )
        elif auditing:
            conn.call_timeout = 20
            await execute(conn, "begin dbms_session.sleep(1); end;")
        async for row in original(conn, *args, **kwargs):
            yield row

    monkeypatch.setattr(store, "read_table", broken)
    with pytest.raises(SnapshotTooOld if failure == "snapshot" else oracledb.Error):
        await export_file(db.registry, db.slug, tmp_path / "broken.glma", settings=FAST)
    assert (await db.registry.pool(db.slug)).busy == 0
    assert not await asyncio.to_thread(lambda: list(tmp_path.glob("*.partial")))
    async with db.connection() as conn:
        assert await one(conn, "select 1 n from audit_log where action='archive.export_started'")
        assert await one(conn, "select 1 n from audit_log where action='archive.export_failed'")


async def test_worker_api_and_snapshot_export_complete_together(
    db: Sandbox, tmp_path: Path
) -> None:
    import httpx
    from pydantic import SecretStr

    from glm.api.app import create_app
    from glm.dto import SourceCreate
    from glm.ingest import service
    from glm.jobs.worker import Worker

    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn, SourceCreate(kind="note", title="Queued 😀𠮷"), b"solar evidence"
        )
    db.registry.settings.owner_token = SecretStr("archive-owner")
    app = create_app(registry=db.registry)
    stream = export_stream(db.registry, db.slug, settings=FAST, without_credentials=True)
    worker = Worker(db.registry)
    try:
        first = await anext(stream)  # The snapshot session remains borrowed while other work runs.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer archive-owner"},
        ) as http:
            count, response = await asyncio.gather(
                worker.tick(), http.get("/api/v1/notebooks/test/sources")
            )
            await worker.drain()
            assert count >= 1 and response.status_code == 200
        data = first + b"".join([part async for part in stream])
        manifest = read_all(io.BytesIO(data))
        assert manifest["contents"]["CHUNKS"]["rows"] == 0
        async with db.connection() as conn:
            row = await one(conn, "select state from jobs where id=:id", {"id": created["job"].id})
            assert row == {"state": "succeeded"}
        assert (await db.registry.pool(db.slug)).busy == 0
        print("CONCURRENT_EXPORT_SESSIONS", (await db.registry.pool(db.slug)).opened, flush=True)
    finally:
        await stream.aclose()
        await worker.drain()
        await app.state.token_usage.close()


async def test_newer_target_credential_markers_apply_to_older_archive(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from test_archive_schema import migration_dir

    from glm.db.sql import execute
    from glm.dto import SourceCreate
    from glm.store import sources

    column = "alter table sources add secret_value varchar2(100)"
    marker = "comment on column sources.secret_value is 'glm:archive=credential'"
    future = max(m.version for m in migrations.discover()) + 1
    added, marked = f"{future:03d}_add_secret.sql", f"{future + 1:03d}_mark_secret.sql"
    old = migration_dir(tmp_path, "old", {added: column})
    new = migration_dir(tmp_path, "new", {added: column, marked: marker})
    async with db.connection() as conn:
        await migrations.migrate(conn, old)
        await sources.create(conn, SourceCreate(kind="note", title="Earlier archive"))
        await execute(conn, "update sources set secret_value='old secret'")
        await conn.commit()
    async with target.connection() as conn:
        await migrations.migrate(conn, new)
    path = tmp_path / "old-secret.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=old)
    result = await restore_file(db.registry, target.slug, path, settings=FAST, migrations_dir=new)
    async with target.connection() as conn:
        assert await one(conn, "select secret_value from sources") == {"secret_value": None}
    assert result["credentials"]["values_left_out"] == 1


async def test_embedding_parameter_change_requires_reembedding(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.db.sql import execute

    path = tmp_path / "params.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    async with target.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update embedding_sets set params=:p",
            {"p": {"document_prefix": "different input: "}},
        )
    result = await restore_file(
        db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
    )
    assert result["reembedding"] is not None


async def test_snapshot_retries_when_a_table_disappears_after_scn(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db.sql import execute

    async with db.connection() as conn:
        await execute(conn, "create table archive_test_disappears (id number)")
        await execute(conn, "insert into archive_test_disappears values (1)")
        await conn.commit()
    snapshot = store.snapshot
    old_scn = None

    async def racing(conn, **kwargs):
        nonlocal old_scn
        scn, at = await snapshot(conn, **kwargs)
        if old_scn is None:
            old_scn = scn
            await execute(conn, "drop table archive_test_disappears purge")
        return scn, at

    monkeypatch.setattr(store, "snapshot", racing)
    result = await export_file(db.registry, db.slug, tmp_path / "catalog.glma", settings=FAST)
    assert result["snapshot"]["scn"] > old_scn


def rewrite_header(path: Path, mutate) -> None:
    from glm.archive.codec import read_varint, varint
    from glm.archive.container import dumps

    data = path.read_bytes()
    records = zlib.decompress(data[9:-32])
    size, pos = read_varint(records, 1)
    header = json.loads(records[pos : pos + size])
    mutate(header)
    payload = dumps(header)
    replaced = data[:9] + zlib.compress(
        b"H" + varint(len(payload)) + payload + records[pos + size :]
    )
    path.write_bytes(replaced + hashlib.sha256(replaced).digest())


async def test_sender_cannot_classify_data_tables_as_disposable_vectors(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.db.sql import execute
    from glm.dto import SourceCreate
    from glm.store import sources

    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep the source"))
    path = tmp_path / "role.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)

    def lie(header):
        next(t for t in header["tables"] if t["name"] == "SOURCES")["role"] = "vectors"

    rewrite_header(path, lie)
    async with target.connection() as conn, transaction(conn):
        await execute(conn, "update embedding_sets set model='different-model'")
    await restore_file(
        db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
    )
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {"title": "Keep the source"}


async def test_json_and_vector_bind_batches_obey_byte_budget(db: Sandbox) -> None:
    import array

    from glm.db.sql import execute

    async with db.connection() as conn:
        await execute(
            conn,
            "create table archive_test_batch (attributes json, embedding vector(8192,float32))",
        )
        calls = store.Calls()
        loader = store.TableLoader(
            conn,
            "ARCHIVE_TEST_BATCH",
            [("ATTRIBUTES", "json"), ("EMBEDDING", "vector")],
            batch_rows=500,
            batch_bytes=64 * 1024,
            calls=calls,
        )
        for i in range(3):
            await loader.add([{"text": str(i) + "x" * 128000}, array.array("f", [0.1]) * 8192])
            assert loader.pending_rows == 0, (
                "large JSON/vector binds must flush before another row accumulates"
            )
        assert await one(conn, "select count(*) n from archive_test_batch") == {"n": 3}


@pytest.mark.parametrize("text", ["[0," * 80 + "0" + "]" * 80, "[0," * 400000 + "0" + "]" * 400000])
def test_json_cells_are_bounded_before_parse(text: str) -> None:
    from glm.archive.codec import parse_json

    with pytest.raises(ArchiveDamaged, match="limit"):
        parse_json(text)


async def test_restore_refuses_a_target_with_an_open_writer(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import NotPrepared
    from glm.db.sql import execute

    path = tmp_path / "quiet.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)
    async with target.connection() as writer:
        await execute(writer, "update notebook set title='Writer is still here'")
        try:
            with pytest.raises(NotPrepared, match="writing"):
                await restore_file(db.registry, target.slug, path, settings=FAST)
        finally:
            await writer.rollback()
    async with target.connection() as conn:
        assert await one(conn, "select title from notebook") == {"title": "還原目標 target"}
        mark = await store.restore_mark(conn)
        # The fence drains writers before claiming the restore; refusal changes nothing.
        assert mark is None


@pytest.mark.parametrize("fixed,key", [("setting_key=-7.5", -7.5), ('42="SETTING_KEY"', 42)])
async def test_seed_rows_are_discovered_from_single_value_primary_keys(
    db: Sandbox, fixed: str, key: float
) -> None:
    from glm.archive import catalog
    from glm.archive.restore import target_state

    async with db.connection() as conn:
        await execute(
            conn,
            "create table zz_settings (setting_key number primary key, "
            f"value varchar2(20), check ({fixed}))",
        )
        await execute(conn, "insert into zz_settings values (:key,'default')", {"key": key})
        await conn.commit()
        state = await target_state(conn)
        assert not state["empty"]
        assert {item["table"] for item in state["content"]} == {"zz_settings"}
        tables = await store.dictionary(conn)
        planned = {
            t.name: t for t in catalog.plan(tables, vector_tables=set(), without_credentials=False)
        }
        assert planned["ZZ_SETTINGS"].seed
        assert planned["LEARN_SCHEDULE_STATE"].seed
        await execute(
            conn,
            "create table zz_data (id number primary key check(id>=0), flag number check(flag=1))",
        )
        await execute(conn, "insert into zz_data values(1,1)")
        await conn.commit()
        state = await target_state(conn)
        assert not state["empty"]
        assert {item["table"] for item in state["content"]} == {"zz_data", "zz_settings"}
        for name, definition in {
            "ZZ_DISABLED": "id number primary key, check(id=1) disable",
            "ZZ_UNVALIDATED": "id number primary key, check(id=1) enable novalidate",
            "ZZ_TEXT_KEY": "id varchar2(10) primary key check(id=1)",
            "ZZ_MULTIPLE": "id number primary key check(id=1 or id=2)",
        }.items():
            await execute(conn, f"create table {name} ({definition})")
            await execute(conn, f"insert into {name} (id) values(1)")
        await execute(conn, "insert into zz_text_key (id) values('01')")
        await conn.commit()
        planned = {
            t.name: t
            for t in catalog.plan(
                await store.dictionary(conn), vector_tables=set(), without_credentials=False
            )
        }
        for name in ("ZZ_DISABLED", "ZZ_UNVALIDATED", "ZZ_TEXT_KEY", "ZZ_MULTIPLE"):
            assert not planned[name].seed, name
