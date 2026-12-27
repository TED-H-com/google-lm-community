"""Archives of tables nobody told the archive about, versions, credentials, damage, encryption."""
# ruff: noqa: F811

import array
import os
import shutil
from decimal import Decimal
from pathlib import Path

import oracledb
import pytest
from archive_support import (
    FAST,
    data_tables,
    table_snapshot,
    target,  # noqa: F401 - fixture
    without_import_origins,
)
from conftest import Sandbox

from glm.archive.backup import backup
from glm.archive.errors import (
    ArchiveDamaged,
    ArchiveTooNew,
    ArchiveTruncated,
    SchemaMismatch,
    UnsupportedColumn,
    WrongPassphrase,
)
from glm.archive.export import export_file
from glm.archive.restore import restore_file, verify_file
from glm.db import migrations, models
from glm.db.sql import execute, identifier, one, rows, transaction
from glm.dto import ChunkInput, SourceCreate, TokenCreate
from glm.embed import FakeEmbedder
from glm.store import archive as archive_store
from glm.store import sources, tokens, vectors

EVERY_TYPE = """-- Test-only: one column of every type an archive must carry.
create table zz_every_type (
 id varchar2(26) primary key,
 source_id varchar2(26) references sources(id) on delete cascade,
 v_char char(5), v_nvarchar nvarchar2(60), v_number number, v_scaled number(14,4),
 v_double binary_double, v_float binary_float,
 v_clob clob, v_blob blob, v_json json,
 v_ts timestamp(9) with time zone, v_plain timestamp(6), v_date date,
 v_ltz timestamp with local time zone,
 v_vec vector(4, float32), v_raw raw(32), v_bool boolean,
 v_secret varchar2(200), locked_by varchar2(100)
)
-- statement
comment on column zz_every_type.v_secret is 'glm:archive=credential - a bot token'
-- statement
create table zz_children (
 id number generated always as identity primary key,
 parent_id varchar2(26) not null references zz_every_type(id) on delete cascade,
 previous_id number references zz_children(id),
 note nvarchar2(100)
)
"""
BIG_TEXT = ("長文 English 😀" * 9000) + "𠮷" + ("x" * 349524) + "𠮷𠮷" + ("尾" * 1000)
BIG_BYTES = os.urandom(3 * 1024 * 1024 + 17)


def migration_dir(tmp_path: Path, name: str, extra: dict[str, str]) -> Path:
    directory = tmp_path / name
    directory.mkdir()
    for path in migrations.default_directory().glob("*.sql"):
        shutil.copy(path, directory / path.name)
    for filename, text in extra.items():
        (directory / filename).write_text(text)
    return directory


async def seed_every_type(db: Sandbox) -> str:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note", title="type test"))
        await sources.add_version(
            conn,
            source.id,
            "型別 type 😀𠮷",
            [ChunkInput(text_content="型別 type 😀𠮷", char_start=0, char_end=10)],
            embeddings=await FakeEmbedder().embed_documents(["型別 type 😀𠮷"]),
        )
        with conn.cursor() as cursor:
            cursor.setinputsizes(
                clob=oracledb.DB_TYPE_CLOB,
                blob=oracledb.DB_TYPE_BLOB,
                json=oracledb.DB_TYPE_JSON,
                vec=oracledb.DB_TYPE_VECTOR,
            )
            await cursor.execute(
                """insert into zz_every_type (id,source_id,v_char,v_nvarchar,v_number,v_scaled,
                v_double,v_float,v_clob,v_blob,v_json,v_ts,v_plain,v_date,v_ltz,v_vec,v_raw,
                v_bool,v_secret,locked_by) values ('A',:src,'ab',:nv,:num,:scaled,:dbl,:flt,
                :clob,:blob,:json,
                to_timestamp_tz('2026-11-01 01:30:00.123456789 America/New_York EDT',
                  'YYYY-MM-DD HH24:MI:SS.FF9 TZR TZD'),
                to_timestamp('2026-02-03 04:05:06.654321','YYYY-MM-DD HH24:MI:SS.FF6'),
                to_date('-0044-03-15 12:00:00','SYYYY-MM-DD HH24:MI:SS'),
                to_timestamp('2026-05-06 07:08:09.5','YYYY-MM-DD HH24:MI:SS.FF'),
                :vec,hextoraw('00FF10'),true,'top-secret-bot-token','worker-7')""",
                {
                    "src": source.id,
                    "nv": "臺灣😀𠮷",
                    "num": Decimal("12345678901234567890.123456789012345678"),
                    "scaled": Decimal("-0.0001"),
                    "dbl": 0.1,
                    "flt": 1.5,
                    "clob": BIG_TEXT,
                    "blob": BIG_BYTES,
                    "json": {"b": 1, "a": [Decimal("1.10"), "x", None], "深": {"z": True}},
                    "vec": array.array("f", [0.1, -0.0, 1e-38, 3.4e38]),
                },
            )
        await execute(conn, "insert into zz_every_type (id) values ('B')")
        await execute(
            conn,
            """insert into zz_every_type (id,v_clob,v_blob,v_json,v_bool)
            values ('C',empty_clob(),empty_blob(),json('null'),false)""",
        )
        await execute(
            conn,
            """insert into zz_every_type (id,v_clob,v_blob,v_json)
            values ('D',:c,hextoraw('0102'),json('[1,2,{"k":"值"}]'))""",
            {"c": "小 𠮷 small"},
        )
        await execute(conn, "insert into zz_children (parent_id,note) values ('A','one 一')")
        await execute(conn, "insert into zz_children (parent_id,note) values ('A','two 二')")
        await execute(conn, "insert into zz_children (parent_id,note) values ('D','three 三')")
        ids = [r["id"] for r in await rows(conn, "select id from zz_children order by id")]
        # A cycle inside the table: 1 -> 3 -> 2 -> 1.
        for child, previous in ((ids[0], ids[2]), (ids[2], ids[1]), (ids[1], ids[0])):
            await execute(
                conn,
                "update zz_children set previous_id=:p where id=:c",
                {"p": previous, "c": child},
            )
        token = await tokens.create(conn, TokenCreate(name="share", scopes=["read"]))
    return token.token


async def test_unknown_tables_every_type_and_credentials(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    directory = migration_dir(tmp_path, "m", {"999_test_every_type.sql": EVERY_TYPE})
    async with db.connection() as conn:
        assert await migrations.migrate(conn, directory) == [999]
    async with target.connection() as conn:
        assert await migrations.migrate(conn, directory) == [999]
    secret = await seed_every_type(db)
    async with db.connection() as source:
        baseline = {
            name: await table_snapshot(source, name, skip=frozenset({"LOCKED_BY"}))
            for name in ("ZZ_EVERY_TYPE", "ZZ_CHILDREN")
        }
    path = tmp_path / "types.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=directory)
    async with db.connection() as source:
        await execute(source, "alter table zz_every_type add archive_comparison_probe number")
    manifest = verify_file(path)
    names = [t["name"] for t in manifest["tables"]]
    assert names.index("ZZ_EVERY_TYPE") < names.index("ZZ_CHILDREN")
    assert names.index("SOURCES") < names.index("ZZ_EVERY_TYPE")
    table_entry = manifest["tables"][names.index("ZZ_EVERY_TYPE")]
    kinds = {c["name"]: c["kind"] for c in table_entry["columns"]}
    assert kinds["V_VEC"] == "vector" and kinds["V_TS"] == "timestamp_tz"
    result = await restore_file(
        db.registry,
        "target",
        path,
        settings=FAST,
        migrations_dir=directory,
        with_credentials=True,
    )
    assert result["verification"]["ok"], result["verification"]
    async with db.connection() as source, target.connection() as restored:
        for name in ("ZZ_EVERY_TYPE", "ZZ_CHILDREN"):
            assert (
                await table_snapshot(restored, name, skip=frozenset({"LOCKED_BY"}))
                == (baseline[name])
            ), name
        row = await one(
            restored,
            """select dbms_lob.getlength(v_clob) lc, dbms_lob.getlength(v_blob) lb,
            locked_by, v_secret from zz_every_type where id='A'""",
        )
        assert row and row["lc"] == len(BIG_TEXT.encode("utf-16-le")) // 2
        assert row["lb"] == len(BIG_BYTES) and row["locked_by"] is None
        assert row["v_secret"] == "top-secret-bot-token"
        empty = await one(
            restored,
            """select dbms_lob.getlength(v_clob) lc, dbms_lob.getlength(v_blob) lb,
            json_serialize(v_json) j, v_json is null jn from zz_every_type where id='C'""",
        )
        assert empty and empty["lc"] == 0 and empty["lb"] == 0 and empty["j"] == "null"
        nulls = await one(restored, "select v_clob, v_json, v_bool from zz_every_type where id='B'")
        assert nulls == {"v_clob": None, "v_json": None, "v_bool": None}
        # Identity columns continue after the restored values.
        await execute(restored, "insert into zz_children (parent_id,note) values ('B','four')")
        await restored.commit()
        assert await tokens.verify(restored, secret, record_use=False)
        assert await data_tables(restored) == await data_tables(source)

    # End the post-export DDL probe before making a second archive at the known schema.
    async with db.connection() as source:
        await execute(source, "alter table zz_every_type drop column archive_comparison_probe")

    # Without credentials: the token and the credential column are left out of the file.
    path2 = tmp_path / "shared.glma"
    await export_file(
        db.registry,
        db.slug,
        path2,
        settings=FAST,
        migrations_dir=directory,
        without_credentials=True,
    )
    async with db.connection() as conn:
        hashes = [r["token_hash"] for r in await rows(conn, "select token_hash from access_tokens")]
    data = path2.read_bytes()
    plain = verify_file(path2)
    by_name = {t["name"]: t for t in plain["tables"]}
    assert by_name["ACCESS_TOKENS"]["omitted"] == "credential material"
    assert by_name["ZZ_EVERY_TYPE"]["redacted_columns"] == ["V_SECRET"]
    assert plain["contents"]["ACCESS_TOKENS"]["rows"] == 0
    import zlib

    inflated = zlib.decompressobj().decompress(data[9:])
    for value in hashes:
        assert value.encode() not in inflated
    assert b"top-secret-bot-token" not in inflated
    assert "臺灣😀𠮷".encode() in inflated  # the rest is there
    result = await restore_file(
        db.registry,
        "target",
        path2,
        settings=FAST,
        migrations_dir=directory,
        replace=True,
        confirm="target",
    )
    assert result["verification"]["ok"]
    async with target.connection() as restored:
        assert await tokens.verify(restored, secret, record_use=False) is None
        assert await one(restored, "select count(*) n from access_tokens") == {"n": 0}
        row = await one(restored, "select v_secret from zz_every_type where id='A'")
        assert row == {"v_secret": None}


async def test_unsupported_type_stops_before_writing(db: Sandbox, tmp_path: Path) -> None:
    directory = migration_dir(
        tmp_path,
        "m",
        {"999_test_interval.sql": "create table zz_odd (id number, span interval day to second)"},
    )
    async with db.connection() as conn:
        await migrations.migrate(conn, directory)
    path = tmp_path / "odd.glma"
    with pytest.raises(UnsupportedColumn, match="ZZ_ODD.SPAN"):
        await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=directory)
    assert not path.exists() and not [n for n in os.listdir(tmp_path) if n.startswith(".odd.glma.")]


async def test_export_preserves_user_table_with_system_prefix(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    directory = migration_dir(
        tmp_path,
        "prefixed",
        {"999_prefixed.sql": "create table sys_owner_note (id number primary key, body clob)"},
    )
    for book in (db, target):
        async with book.connection() as conn:
            await migrations.migrate(conn, directory)
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "insert into sys_owner_note values (1,:body)", {"body": "owner data"})

    path = tmp_path / "prefixed.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=directory)
    manifest = verify_file(path)
    assert "SYS_OWNER_NOTE" in {table["name"] for table in manifest["tables"]}
    restored = await restore_file(
        db.registry, target.slug, path, settings=FAST, migrations_dir=directory
    )
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        assert await one(conn, "select body from sys_owner_note where id=1") == {
            "body": "owner data"
        }


async def test_vector_index_exports_backs_up_and_restores(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """A notebook with a vector index can be exported, backed up and restored."""
    passages = [f"Passage number {i}." for i in range(40)]
    async with db.connection() as conn:
        active = await vectors.active(conn)
        async with transaction(conn):
            source = await sources.create(conn, SourceCreate(kind="note", title="vector note"))
            text = "\n".join(passages)
            offset = 0
            inputs = []
            for passage in passages:
                inputs.append(
                    ChunkInput(
                        text_content=passage, char_start=offset, char_end=offset + len(passage)
                    )
                )
                offset += len(passage) + 1
            await sources.add_version(
                conn,
                source.id,
                text,
                inputs,
                embeddings=await FakeEmbedder().embed_documents(passages),
            )
        await execute(
            conn,
            f"create vector index test_ivf on {identifier(active.table_name)}(embedding) "
            "organization neighbor partitions distance cosine with target accuracy 90",
        )
        aux = await rows(
            conn, "select table_name from user_tables where table_name like 'VECTOR$%'"
        )
    assert aux, "the vector index keeps auxiliary tables"
    path = tmp_path / "vector.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    names = {table["name"] for table in verify_file(path)["tables"]}
    assert not any(name.startswith("VECTOR$") for name in names)
    saved = await backup(db.registry, [db.slug], tmp_path / "backups", settings=FAST)
    assert saved[0]["ok"] is True, saved[0].get("error")
    restored = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        found = await one(conn, "select count(*) n from chunks")
    assert found is not None and int(found["n"]) == len(passages)


async def test_long_vector_index_name_exports_backs_up_and_restores(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """A 95-character IVF name is truncated in the auxiliary tables and still archives.

    Oracle keeps those tables at 128 bytes, so the index name itself is not in them.
    """
    passages = [f"Passage number {i} about a long index." for i in range(32)]
    index_name = "VEC_" + ("X" * 91)
    assert len(index_name) == 95
    async with db.connection() as conn:
        active = await vectors.active(conn)
        async with transaction(conn):
            source = await sources.create(conn, SourceCreate(kind="note", title="long index"))
            text = "\n".join(passages)
            offset = 0
            inputs = []
            for passage in passages:
                inputs.append(
                    ChunkInput(
                        text_content=passage, char_start=offset, char_end=offset + len(passage)
                    )
                )
                offset += len(passage) + 1
            await sources.add_version(
                conn,
                source.id,
                text,
                inputs,
                embeddings=await FakeEmbedder().embed_documents(passages),
            )
        await execute(
            conn,
            f"create vector index {identifier(index_name)} "
            f"on {identifier(active.table_name)}(embedding) "
            "organization neighbor partitions distance cosine with target accuracy 90",
        )
        aux = await rows(
            conn, "select table_name from user_tables where table_name like 'VECTOR$%'"
        )
    names_aux = [row["table_name"] for row in aux]
    assert len(names_aux) >= 2, names_aux
    assert all(len(name) == 128 for name in names_aux), names_aux
    assert all(index_name not in name for name in names_aux), names_aux
    path = tmp_path / "long-vector.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    archived = {table["name"] for table in verify_file(path)["tables"]}
    assert not any(name.startswith("VECTOR$") for name in archived)
    saved = await backup(db.registry, [db.slug], tmp_path / "backups", settings=FAST)
    assert saved[0]["ok"] is True, saved[0].get("error")
    restored = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        found = await one(conn, "select count(*) n from chunks")
    assert found is not None and int(found["n"]) == len(passages)


async def test_export_refuses_unrepresentable_user_table(db: Sandbox, tmp_path: Path) -> None:
    async with db.connection() as conn:
        await execute(conn, 'create table "DR$OWNER_NOTE" (id number)')
    path = tmp_path / "unrepresentable.glma"
    with pytest.raises(SchemaMismatch, match=r"DR\$OWNER_NOTE"):
        await export_file(db.registry, db.slug, path, settings=FAST)
    assert not path.exists()


@pytest.mark.onnx
async def test_backup_of_a_loaded_model_omits_mining_tables(db: Sandbox, tmp_path: Path) -> None:
    """DM$ tables of an in-database mining model stay out of a successful backup."""
    async with db.connection() as conn:
        await models.load(conn, Path(os.environ["GLM_ONNX_MODEL_PATH"]))
        kept = await rows(conn, "select table_name from user_tables where table_name like 'DM$%'")
    assert kept, "a loaded model keeps DM$ tables in the database"
    directory = tmp_path / "backups"
    result = await backup(db.registry, [db.slug], directory, settings=FAST)
    assert result[0]["ok"] is True, result[0].get("error")
    archived = {table["name"] for table in verify_file(Path(result[0]["file"]))["tables"]}
    assert not any(name.startswith("DM$") for name in archived)


UPGRADE = """alter table sources add (archive_test_flag number default 7 not null)
-- statement
update notebook set settings = json_transform(settings, set '$.upgraded' = 'yes')
-- statement
update sources set archive_test_flag = 8 where kind = 'note'
"""


async def test_older_archive_upgrades_like_in_place_and_newer_is_refused(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    async with db.connection() as conn, transaction(conn):
        for title in ("舊筆記 old note", "second 二"):
            source = await sources.create(conn, SourceCreate(kind="note", title=title))
            text = f"{title} 😀𠮷 content"
            await sources.add_version(
                conn,
                source.id,
                text,
                [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
                embeddings=await FakeEmbedder().embed_documents([text]),
            )
    old = tmp_path / "old.glma"
    await export_file(db.registry, db.slug, old, settings=FAST)
    newer = migration_dir(tmp_path, "new", {"999_test_upgrade.sql": UPGRADE})
    result = await restore_file(db.registry, "target", old, settings=FAST, migrations_dir=newer)
    assert result["migrations_applied_after_load"] == [999]
    async with db.connection() as conn:
        assert await migrations.migrate(conn, newer) == [999]  # the in-place upgrade
    async with db.connection() as source, target.connection() as restored:
        notebook_columns = (await archive_store.dictionary(restored))["NOTEBOOK"].columns
        for name in await data_tables(source):
            if name == "AUDIT_LOG":
                continue
            actual = await table_snapshot(restored, name)
            if name == "NOTEBOOK":
                index = [c.name for c in notebook_columns].index("SETTINGS")
                actual = without_import_origins(actual, index)
            assert actual == await table_snapshot(source, name), name
        settings = await one(restored, "select json_value(settings,'$.upgraded') u from notebook")
        assert settings == {"u": "yes"}
        flags = await rows(restored, "select distinct archive_test_flag f from sources")
        assert {r["f"] for r in flags} == {8}
    assert (await db.registry.probe("target", force=True)).state == "ready"

    # An archive made with a migration this installation does not have is refused.
    newest = tmp_path / "newest.glma"
    await export_file(db.registry, db.slug, newest, settings=FAST, migrations_dir=newer)
    with pytest.raises(ArchiveTooNew, match="999_test_upgrade.sql"):
        await restore_file(db.registry, "target", newest, settings=FAST)


async def test_damage_is_refused_before_writing(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    path = tmp_path / "plain.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    data = bytearray(path.read_bytes())
    damaged = tmp_path / "damaged.glma"
    data[len(data) // 2] ^= 0x10
    damaged.write_bytes(bytes(data))
    with pytest.raises(ArchiveDamaged):
        verify_file(damaged)
    truncated = tmp_path / "truncated.glma"
    truncated.write_bytes(path.read_bytes()[:-10])
    with pytest.raises(ArchiveTruncated):
        verify_file(truncated)
    for bad, error in ((damaged, ArchiveDamaged), (truncated, ArchiveTruncated)):
        with pytest.raises(error):
            await restore_file(db.registry, "target", bad, settings=FAST)
    async with target.connection() as conn:
        assert await one(conn, "select title from notebook") == {"title": "還原目標 target"}
        assert await one(conn, "select 1 n from archive_restore") is None
    assert (await db.registry.probe("target", force=True)).state == "ready"


async def test_encrypted_archive(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    passage = "加密段落 encrypted passage 😀𠮷 unique-marker-4711"
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note", title="祕密標題 secret"))
        await sources.add_version(
            conn,
            source.id,
            passage,
            [ChunkInput(text_content=passage, char_start=0, char_end=len(passage))],
            embeddings=await FakeEmbedder().embed_documents([passage]),
        )
    secret = "長密語 correct horse battery staple"
    path = tmp_path / "secret.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, passphrase=secret)
    data = path.read_bytes()
    for text in ("測試 notebook", "祕密標題", passage, "unique-marker-4711", "SOURCES"):
        assert text.encode() not in data
    assert verify_file(path, secret)["notebook"]["title"] == "測試 notebook"
    with pytest.raises(WrongPassphrase):
        verify_file(path, "not the right passphrase")
    cut = tmp_path / "cut.glma"
    cut.write_bytes(data[: len(data) - 50])
    with pytest.raises(ArchiveTruncated):
        verify_file(cut, secret)
    flipped = bytearray(data)
    flipped[len(data) // 2] ^= 0x01
    broken = tmp_path / "broken.glma"
    broken.write_bytes(bytes(flipped))
    with pytest.raises(ArchiveDamaged):
        verify_file(broken, secret)
    result = await restore_file(db.registry, "target", path, settings=FAST, passphrase=secret)
    assert result["verification"]["ok"] and result["archive"]["encrypted"]
    async with target.connection() as conn:
        found = await one(
            conn, "select text_content from chunks where source_id=:s", {"s": source.id}
        )
        assert found == {"text_content": passage}
