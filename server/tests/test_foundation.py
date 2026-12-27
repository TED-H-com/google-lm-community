import asyncio
import hashlib
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args

from glm.api.app import create_app
from glm.db import lifecycle, migrations
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import execute, one
from glm.dto import DatabaseInfo, NotebookPatch
from glm.store import notebook, schedules, vectors


async def test_bootstrap_init_registry(raw_db: Sandbox) -> None:
    reg = raw_db.registry
    assert (await reg.probe("test")).state == "uninitialized"
    await lifecycle.bootstrap(raw_db.config, admin_args()["user"], admin_args()["password"])
    async with raw_db.connection() as conn:
        await migrations.migrate(conn)
        assert (await reg.probe("test")).state == "uninitialized"
    first = await lifecycle.initialize(reg, "test", "Notebook 研究", "fake")
    second = await lifecycle.initialize(reg, "test", "Ignored on retry", "fake")
    assert first.id == second.id and second.title == "Notebook 研究"
    info = await reg.probe("test")
    assert info.state == "ready" and info.schema_version == max(
        m.version for m in migrations.discover()
    )
    async with raw_db.connection() as conn:
        assert len(await vectors.list_sets(conn)) == 1
        assert sum(s.name == "keepalive" for s in await schedules.list_schedules(conn)) == 1
        updated = await notebook.update(conn, NotebookPatch(settings={"language": "zh-TW"}))
        assert updated.settings == {"language": "zh-TW"}
        updated = await notebook.update(
            conn,
            NotebookPatch(
                title="新標題", description="x" * 5000, icon="📚", settings={"theme": "light"}
            ),
        )
        assert updated.settings == {"language": "zh-TW", "theme": "light"}
        await conn.commit()
        diagnosis = await lifecycle.check(conn)
        assert diagnosis.checks == {
            "connectivity": True,
            "privileges": True,
            "oracle_text": True,
            "vector_type": True,
            "model_present": False,
        }
        await execute(conn, "delete from schema_migrations where version=1")
        await conn.commit()
    assert (await reg.probe("test", force=True)).state == "needs_migration"


async def test_registry_reload_timeout(db: Sandbox) -> None:
    old_pool = await db.registry.pool("test")
    with db.path.open("a") as file:
        file.write(
            '\n[databases.offline]\ndsn="127.0.0.1:1/absent"\nuser="NO_SUCH_USER"\npassword="unused"\n'
        )
    infos = await asyncio.wait_for(db.registry.list(), 5)
    assert {info.state for info in infos} == {"ready", "unreachable"}
    assert next(info for info in infos if info.slug == "offline").error
    assert await db.registry.pool("test") is old_pool
    db.path.write_text(db.path.read_text().replace("quota_gb = 20", "quota_gb = 10"))
    assert await db.registry.pool("test") is old_pool
    with pytest.raises(KeyError):
        await db.registry.pool("unknown")


async def test_registry_reloads_same_size_replacement_with_preserved_mtime(db: Sandbox) -> None:
    async with db.connection():
        pass
    original = (await db.registry.entries())[db.slug]
    old_pool = await db.registry.pool(db.slug)
    original_stat = db.path.stat()
    replacement_user = original.user[:-1] + ("A" if original.user[-1] != "A" else "B")
    replacement = db.path.with_name("replacement.toml")
    replacement.write_text(db.path.read_text().replace(original.user, replacement_user))
    os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert replacement.stat().st_size == original_stat.st_size
    assert replacement.stat().st_mtime_ns == original_stat.st_mtime_ns
    os.replace(replacement, db.path)

    assert (await db.registry.entries())[db.slug].user == replacement_user
    assert await db.registry.pool(db.slug) is not old_pool

    # A same-inode edit with restored mtime must also be detected via ctime.
    previous = db.path.stat()
    db.path.write_text(db.path.read_text().replace(replacement_user, original.user))
    os.utime(db.path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    changed = db.path.stat()
    assert changed.st_ino == previous.st_ino and changed.st_size == previous.st_size
    assert changed.st_mtime_ns == previous.st_mtime_ns
    assert changed.st_ctime_ns != previous.st_ctime_ns
    assert (await db.registry.entries())[db.slug].user == original.user


async def test_registry_reload_stamp_belongs_to_the_parsed_file(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db import registry as registry_module

    original = (await db.registry.entries())[db.slug].user
    middle = original[:-1] + ("A" if original[-1] != "A" else "B")
    newest = original[:-1] + ("C" if original[-1] != "C" else "D")
    content = db.path.read_text()
    first = db.path.with_name("middle.toml")
    last = db.path.with_name("newest.toml")
    first.write_text(content.replace(original, middle))
    last.write_text(content.replace(original, newest))
    os.replace(first, db.path)
    load = registry_module.tomllib.load
    replaced = False

    def replace_during_parse(file):
        nonlocal replaced
        if not replaced:
            replaced = True
            os.replace(last, db.path)
        return load(file)

    monkeypatch.setattr(registry_module.tomllib, "load", replace_during_parse)
    assert (await db.registry.entries())[db.slug].user == middle
    assert (await db.registry.entries())[db.slug].user == newest


async def test_migrations_order_gap_recovery(raw_db: Sandbox, tmp_path: Path) -> None:
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "003_third.sql").write_text("insert into example_table(id) values (3);")
    (directory / "001_first.sql").write_text("create table example_table(id number primary key);")
    bad = directory / "010_failure.sql"
    bad.write_text("insert into example_table(id) values (10);\n-- statement\nthis is invalid SQL;")
    async with raw_db.connection() as conn:
        with pytest.raises(Exception, match="ORA-"):
            await migrations.migrate(conn, directory)
        assert await one(conn, "select count(*) n from example_table") == {"n": 2}
        bad.write_text(
            "insert into example_table(id) values (10);\n-- statement\n"
            "begin insert into example_table(id) values (11); end;"
        )
        assert await migrations.migrate(conn, directory) == [10]
        assert await migrations.migrate(conn, directory) == []
        (directory / "002_gap.sql").write_text("insert into example_table(id) values (2);")
        assert await migrations.migrate(conn, directory) == [2]
        assert await one(conn, "select count(*) n from example_table") == {"n": 4}
        bad.write_text(bad.read_text() + "\n-- changed")
        with pytest.raises(ValueError, match="checksum"):
            await migrations.migrate(conn, directory)


async def test_migration_recovers_after_ddl_before_step_record(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_execute = migrations.execute
    interrupted = False

    async def fail_before_first_step_record(conn, sql: str, binds=None) -> int:
        nonlocal interrupted
        if not interrupted and "insert into schema_migration_steps" in sql:
            interrupted = True
            raise RuntimeError("lost connection after DDL before step record")
        return await real_execute(conn, sql, binds)

    async with raw_db.connection() as conn:
        with monkeypatch.context() as patch:
            patch.setattr(migrations, "execute", fail_before_first_step_record)
            with pytest.raises(RuntimeError, match="lost connection after DDL"):
                await migrations.migrate(conn, versions={1})
        assert await migrations.migrate(conn, versions={1}) == [1]

        directory = tmp_path / "migrations"
        directory.mkdir()
        (directory / "999_extra.sql").write_text(
            "create table recover_t(id number primary key);\n"
            "-- statement\n"
            "alter table recover_t add (name varchar2(20));\n"
            "-- statement\n"
            "create index recover_t_name_idx on recover_t(name);\n"
        )
        interrupted_step_one = False

        async def fail_before_second_step_record(conn, sql: str, binds=None) -> int:
            nonlocal interrupted_step_one
            if (
                not interrupted_step_one
                and "insert into schema_migration_steps" in sql
                and binds
                and binds.get("v") == 999
                and binds.get("s") == 1
            ):
                interrupted_step_one = True
                raise RuntimeError("lost connection after alter table")
            return await real_execute(conn, sql, binds)

        with monkeypatch.context() as patch:
            patch.setattr(migrations, "execute", fail_before_second_step_record)
            with pytest.raises(RuntimeError, match="lost connection after alter table"):
                await migrations.migrate(conn, directory, versions={999})
        assert await migrations.migrate(conn, directory, versions={999}) == [999]

        (directory / "1000_duplicate_second_step.sql").write_text(
            "create table recover_dup(id number primary key);\n"
            "-- statement\n"
            "create table recover_dup(id number primary key);\n"
        )
        with pytest.raises(Exception, match="ORA-00955"):
            await migrations.migrate(conn, directory, versions={1000})


async def test_concurrent_migration_is_refused(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from glm.api.app import create_app

    await lifecycle.bootstrap(raw_db.config, admin_args()["user"], admin_args()["password"])
    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "001_concurrent.sql").write_text(
        "create table concurrent_a(id number primary key);\n"
        "-- statement\n"
        "create table concurrent_b(id number primary key);\n"
    )
    real_execute = migrations.execute
    after_first_ddl = asyncio.Event()
    release_first = asyncio.Event()

    async def slow_first_migration(conn, sql: str, binds=None) -> int:
        result = await real_execute(conn, sql, binds)
        if "create table concurrent_a" in sql and not after_first_ddl.is_set():
            after_first_ddl.set()
            await release_first.wait()
        return result

    raw_db.registry.settings.auth_disabled = True
    app = create_app(registry=raw_db.registry)

    async def run_first() -> list[int]:
        async with raw_db.connection() as conn1:
            return await migrations.migrate(conn1, directory)

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "execute", slow_first_migration)
        patch.setattr(migrations, "default_directory", lambda: directory)
        first_task = asyncio.create_task(run_first())
        await asyncio.wait_for(after_first_ddl.wait(), 10)
        try:
            async with raw_db.connection() as conn2:
                with pytest.raises(migrations.MigrationRunning, match="try again"):
                    await migrations.migrate(conn2, directory)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                res = await client.post("/api/v1/notebooks/test/migrate")
                assert res.status_code == 409, res.text
                assert res.json()["code"] == "migration_running"
                assert "try again" in res.json()["detail"].lower()
        finally:
            release_first.set()
        assert await asyncio.wait_for(first_task, 10) == [1]

    async with raw_db.connection() as conn:
        assert await migrations.migrate(conn, directory) == []


def _e12_hold_migration() -> migrations.Migration:
    """One pending statement. Real migration checksums stay the ones already applied."""
    statement = "create table e12_hold(id number primary key)"
    return migrations.Migration(
        99012,
        "99012_e12_hold.sql",
        hashlib.sha256(statement.encode()).hexdigest(),
        [statement],
    )


async def _e12_reset_pool(db: Sandbox, *, pool_max: int) -> None:
    """The fixture's pool was built at the default max; the next acquire must use this one."""
    db.registry.settings.pool_max = pool_max
    db.registry.settings.connect_timeout = 2
    db.registry.settings.auth_disabled = True
    pool = db.registry._pools.pop(db.slug, None)
    if pool is not None:
        await pool.close()


@asynccontextmanager
async def _e12_during_first_ddl(monkeypatch: pytest.MonkeyPatch, first) -> AsyncIterator[None]:
    """Run ``first`` until its new migration statement, then let the caller send the contender."""
    real_execute = migrations.execute
    real_discover = migrations.discover
    extra = _e12_hold_migration()
    holding = asyncio.Event()
    release = asyncio.Event()

    async def slow_first_statement(conn, sql: str, binds=None) -> int:
        result = await real_execute(conn, sql, binds)
        if "create table e12_hold" in sql and not holding.is_set():
            holding.set()
            await release.wait()
        return result

    def discover_with_hold(directory: Path | None = None) -> list[migrations.Migration]:
        found = [item for item in real_discover(directory) if item.version != extra.version]
        found.append(extra)
        found.sort(key=lambda item: item.version)
        return found

    monkeypatch.setattr(migrations, "execute", slow_first_statement)
    monkeypatch.setattr(migrations, "discover", discover_with_hold)
    task = asyncio.create_task(first())
    try:
        await asyncio.wait_for(holding.wait(), 30)
        yield
    finally:
        release.set()
        await asyncio.wait_for(task, 30)


def _e12_migration_running(response, elapsed: float) -> None:
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "migration_running", body
    assert "try again" in body["detail"].lower()
    assert elapsed < 2, elapsed


async def test_e12_concurrent_init_answers_migration_running(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second POST /init during DDL is 409 migration_running, not an unhandled 500."""
    import time

    import httpx

    from glm.api.app import create_app

    await _e12_reset_pool(db, pool_max=4)
    app = create_app(registry=db.registry)
    body = {"title": "E12", "embedding": "fake"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            timeout=30,
        ) as client:

            async def first() -> None:
                res = await client.post(f"/api/v1/notebooks/{db.slug}/init", json=body)
                assert res.status_code == 200, res.text

            async with _e12_during_first_ddl(monkeypatch, first):
                started = time.monotonic()
                second = await client.post(f"/api/v1/notebooks/{db.slug}/init", json=body)
                _e12_migration_running(second, time.monotonic() - started)
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_e12_restore_clear_at_pool_max_4_answers_migration_running(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two restore-clears at pool_max 4: the second is 409 at once, not a pool timeout."""
    import time

    import httpx

    from glm.api.app import create_app
    from glm.store import archive as archive_store

    async with db.connection() as conn:
        await archive_store.set_mark(
            conn,
            restore_id="01JE12CLEAR000000000000000",
            state="failed",
            phase="migrating",
            actor="user:owner",
            archive={},
            target={"dropped": True},
        )
        # set_mark replaces the newest checksum with the restore sentinel. Put the real
        # checksum back so the pending statement below is the only migration left to run.
        latest = migrations.discover()[-1]
        await archive_store.journal_set_checksum(conn, latest.version, latest.checksum)
        await conn.commit()
    await _e12_reset_pool(db, pool_max=4)
    app = create_app(registry=db.registry)
    path = f"/api/v1/notebooks/{db.slug}/archive/restore-clear"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            timeout=30,
            headers={"X-GLM-Request": "1"},
        ) as client:

            async def first() -> None:
                res = await client.post(path)
                assert res.status_code == 200, res.text

            async with _e12_during_first_ddl(monkeypatch, first):
                started = time.monotonic()
                second = await client.post(path)
                _e12_migration_running(second, time.monotonic() - started)
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_e12_migrate_at_pool_max_2_answers_migration_running(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two POST /migrate calls at pool_max 2: the second is 409 at once, not a pool timeout."""
    import time

    import httpx

    from glm.api.app import create_app

    await _e12_reset_pool(db, pool_max=2)
    app = create_app(registry=db.registry)
    path = f"/api/v1/notebooks/{db.slug}/migrate"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            timeout=30,
        ) as client:

            async def first() -> None:
                res = await client.post(path)
                assert res.status_code == 200, res.text

            async with _e12_during_first_ddl(monkeypatch, first):
                started = time.monotonic()
                second = await client.post(path)
                _e12_migration_running(second, time.monotonic() - started)
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_missing_secret_does_not_break_listing(db: Sandbox) -> None:
    with db.path.open("a") as file:
        file.write(
            '\n[databases.missing_secret]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            'password_env="GLM_NONEXISTENT_PASSWORD_FOR_TEST"\n'
        )
    info = {item.slug: item for item in await db.registry.list()}
    assert info["test"].state == "ready"
    assert info["missing_secret"].state == "unreachable"


def _stopped_notebooks(db: Sandbox, count: int) -> list[str]:
    slugs = [f"stopped{index}" for index in range(count)]
    blocks = "".join(
        f'[databases.{slug}]\ndsn="127.0.0.1:1/absent"\nuser="X"\npassword="unused"\n\n'
        for slug in slugs
    )
    db.path.write_text(blocks + db.path.read_text())
    return slugs


def _hang_notebooks(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, slugs: set[str], delay: float
) -> None:
    from glm.db import registry as registry_module

    # The production deadline is long enough for a live notebook. The test shortens it
    # when the constant exists; without the bound, listing still waits out `delay`.
    monkeypatch.setattr(registry_module, "LIST_DEADLINE_SECONDS", 1.5, raising=False)
    original = db.registry.probe

    async def probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug in slugs:
            await asyncio.sleep(delay)
            return DatabaseInfo(slug=slug, state="unreachable", error="still waiting")
        return await original(slug, force=force, include_counts=include_counts)

    monkeypatch.setattr(db.registry, "probe", probe)


async def test_notebook_list_marks_a_stopped_database_timed_out(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    slugs = set(_stopped_notebooks(db, 1))
    _hang_notebooks(db, monkeypatch, slugs, 6)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    started = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
    ) as client:
        response = await client.get("/api/v1/notebooks")
    elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    items = {item["slug"]: item for item in response.json()["items"]}
    assert items["test"]["state"] == "ready"
    assert items["stopped0"]["state"] == "unreachable"
    assert items["stopped0"]["error"] == "timeout"
    assert "still waiting" not in response.text
    assert elapsed < 4, elapsed
    duplicates = {item.slug: item for item in await db.registry.duplicates()}
    assert duplicates["stopped0"].state == "unreachable"
    assert duplicates["stopped0"].error == "timeout"


async def test_storage_summary_returns_healthy_notebooks_while_others_are_stopped(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    slugs = set(_stopped_notebooks(db, 5))
    _hang_notebooks(db, monkeypatch, slugs, 6)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    started = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
    ) as client:
        response = await client.get("/api/v1/notebook-storage")
    elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["test"]["quota_bytes"] > 0
    assert all(body[slug] is None for slug in slugs)
    assert elapsed < 4, elapsed


async def test_listing_marks_the_later_copy_of_a_notebook(db: Sandbox) -> None:
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    db.path.write_text(
        db.path.read_text()
        + db.path.read_text()
        .replace("[databases.test]", "[databases.copy]")
        .replace(dsn, alternate)
    )
    info = {item.slug: item for item in await db.registry.list()}
    assert info["test"].duplicate_of is None
    assert info["copy"].duplicate_of == "test"
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/notebooks")
    assert response.status_code == 200
    items = {item["slug"]: item for item in response.json()["items"]}
    assert items["copy"]["duplicate_of"] == "test"
    assert "duplicate_of" not in items["test"]
    assert all("notebook_id" not in item for item in items.values())
    original, copy = db.path.read_text().split("[databases.copy]", 1)
    assert original
    db.path.write_text("[databases.copy]" + copy)
    remaining = await db.registry.list()
    assert len(remaining) == 1 and remaining[0].duplicate_of is None


async def test_closed_archive_fence_still_marks_duplicate_notebooks(db: Sandbox) -> None:
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    original = db.path.read_text()
    db.path.write_text(
        original + original.replace("[databases.test]", "[databases.copy]").replace(dsn, alternate)
    )
    async with db.connection() as conn:
        await execute(conn, "update archive_fence set closed=1 where singleton=1")
        await conn.commit()
    db.registry.invalidate("test")
    info = {item.slug: item for item in await db.registry.list()}
    assert info["test"].state == "needs_migration"
    assert info["test"].notebook_id is not None
    assert info["copy"].state == "needs_migration"
    assert info["copy"].notebook_id == info["test"].notebook_id
    assert info["copy"].duplicate_of == "test"


async def test_fence_closed_after_readiness_keeps_notebook_identity(db: Sandbox) -> None:
    ready = await db.registry.probe("test", force=True)
    assert ready.state == "ready" and ready.notebook_id is not None
    async with db.connection() as conn:
        await execute(conn, "update archive_fence set closed=1 where singleton=1")
        await conn.commit()
    info = await db.registry.probe("test", include_counts=True)
    assert info.state == "needs_migration"
    assert info.notebook_id == ready.notebook_id


async def test_alias_with_other_credentials_returns_configuration_error(
    db: Sandbox, tmp_path: Path
) -> None:
    assert db.config.password_env is not None
    password_file = tmp_path / "wrong-password"
    password_file.write_text("wrong-password")
    original = db.path.read_text()
    alias = original.replace("[databases.test]", "[databases.copy]").replace(
        f'password_env = "{db.config.password_env}"', f'password_file = "{password_file}"'
    )
    db.path.write_text(original + alias)
    async with db.connection():
        pass
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/notebooks/copy/init", json={"title": "Copy", "embedding": "fake"}
        )
    assert response.status_code == 503
    assert response.json()["code"] == "notebook_configuration_unavailable"
    assert str(password_file) not in response.text
    assert "copy" not in response.text and "test" not in response.text


async def test_unopened_pool_does_not_displace_working_alias(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert db.config.password_env is not None
    wrong_file = tmp_path / "wrong-password"
    wrong_file.write_text("wrong-password")
    original = db.path.read_text()
    broken_first = (
        original.replace("[databases.test]", "[databases.aa_broken]").replace(
            f'password_env = "{db.config.password_env}"', f'password_file = "{wrong_file}"'
        )
        + original
    )
    await db.registry.close()
    db.path.write_text(broken_first)
    first = {item.slug: item for item in await db.registry.list()}
    second = {item.slug: item for item in await db.registry.list()}
    assert first["test"].state == "ready"
    assert first["aa_broken"].state != "ready"
    assert second["test"].state == "ready"
    assert second["aa_broken"].state != "ready"
    assert second["aa_broken"].error == "notebook_configuration_unavailable"
    async with db.connection() as conn:
        assert await one(conn, "select 1 n from dual") == {"n": 1}

    attempts = 0
    connect_async = oracledb.connect_async

    def counted_connect(*args: object, **kwargs: object):
        nonlocal attempts
        attempts += 1
        return connect_async(*args, **kwargs)

    monkeypatch.setattr(oracledb, "connect_async", counted_connect)
    with pytest.raises(MissingNotebookConfiguration):
        async with db.registry.connection("aa_broken"):
            pass
    assert attempts == 0

    working_first = original + original.replace(
        "[databases.test]", "[databases.zz_broken]"
    ).replace(f'password_env = "{db.config.password_env}"', f'password_file = "{wrong_file}"')
    await db.registry.close()
    db.path.write_text(working_first)
    first = {item.slug: item for item in await db.registry.list()}
    second = {item.slug: item for item in await db.registry.list()}
    assert first["test"].state == "ready"
    assert first["zz_broken"].state != "ready"
    assert second["test"].state == "ready"
    assert second["zz_broken"].state != "ready"
    assert second["zz_broken"].error == "notebook_configuration_unavailable"
    async with db.connection() as conn:
        assert await one(conn, "select 1 n from dual") == {"n": 1}
    attempts = 0
    with pytest.raises(MissingNotebookConfiguration):
        async with db.registry.connection("zz_broken"):
            pass
    assert attempts == 0

    await db.registry.close()
    db.path.write_text(original + original.replace("[databases.test]", "[databases.copy]"))
    assert await db.registry.pool("test") is await db.registry.pool("copy")
    async with db.connection():
        assert await db.registry.pool("test") is await db.registry.pool("copy")


async def test_duplicates_keeps_entry_with_unavailable_configuration(db: Sandbox) -> None:
    db.path.write_text(
        db.path.read_text() + '\n[databases.missing_env]\ndsn = "127.0.0.1:1/absent"\n'
        'user = "NO_SUCH_USER"\npassword_env = "GLM_UNSET_PASSWORD_VAR"\n'
    )
    duplicates = {item.slug: item for item in await db.registry.duplicates()}
    assert duplicates["test"].state == "ready"
    assert duplicates["missing_env"].state == "unreachable"
    assert duplicates["missing_env"].error == "notebook_configuration_unavailable"


async def test_refused_login_is_remembered_until_changed_or_expired(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.channels.service import Runtime
    from glm.channels.types import Inbound

    assert db.config.password_env is not None
    assert db.config.user != admin_args()["user"]
    correct_password = os.environ[db.config.password_env]
    wrong_file = tmp_path / "wrong-password"
    wrong_file.write_text("wrong-password-1")
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    original = db.path.read_text()
    broken_entry = (
        original.replace("[databases.test]", "[databases.broken]")
        .replace(dsn, alternate)
        .replace(
            f'password_env = "{db.config.password_env}"',
            f'password_file = "{wrong_file}"',
        )
    )
    await db.registry.close()
    db.path.write_text(original + broken_entry)

    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    channels = Runtime(db.registry, clock=lambda: now)

    broken_attempts = 0
    connect_async = oracledb.connect_async

    def counted_connect(*args: object, **kwargs: object):
        nonlocal broken_attempts
        if kwargs.get("dsn") == alternate:
            assert kwargs.get("user") == db.config.user
            assert kwargs.get("user") != admin_args()["user"]
            broken_attempts += 1
        return connect_async(*args, **kwargs)

    monkeypatch.setattr(oracledb, "connect_async", counted_connect)

    first_list = {item.slug: item for item in await db.registry.list()}
    assert first_list["test"].state == "ready"
    assert first_list["broken"].state == "unreachable"
    assert "ORA-01017" in (first_list["broken"].error or "")

    now += 15.0
    with pytest.raises(oracledb.DatabaseError) as exc_info:
        async with db.registry.connection("broken"):
            pass
    assert getattr(exc_info.value.args[0], "code", 0) == 1017

    now += 15.0
    locations = {loc.slug: loc for loc in await channels.locate("bot", Inbound(id="m1", chat="c1"))}
    assert locations["test"].status == "not_bound"
    assert locations["broken"].status == "unknown"

    now += 15.0
    second_list = {item.slug: item for item in await db.registry.list()}
    assert second_list["test"].state == "ready"
    assert second_list["broken"].state == "unreachable"
    assert "ORA-01017" in (second_list["broken"].error or "")

    now += 15.0
    with pytest.raises(oracledb.DatabaseError) as exc_info:
        async with db.registry.connection("broken"):
            pass
    assert getattr(exc_info.value.args[0], "code", 0) == 1017

    now += 15.0
    locations = {loc.slug: loc for loc in await channels.locate("bot", Inbound(id="m2", chat="c1"))}
    assert locations["test"].status == "not_bound"
    assert locations["broken"].status == "unknown"

    async with db.connection() as conn:
        assert await one(conn, "select 1 n from dual") == {"n": 1}

    assert broken_attempts == 1

    wrong_file.write_text(correct_password)
    async with db.registry.connection("broken") as conn:
        assert await one(conn, "select 1 n from dual") == {"n": 1}
    assert broken_attempts == 2
    healed = {item.slug: item for item in await db.registry.list()}
    assert healed["test"].state == "ready"
    assert healed["broken"].state == "ready"

    await db.registry.close()
    wrong_file.write_text("wrong-password-2")
    broken_attempts = 0
    refused_list = {item.slug: item for item in await db.registry.list()}
    assert refused_list["test"].state == "ready"
    assert refused_list["broken"].state == "unreachable"
    assert broken_attempts == 1

    now += 60.0
    with pytest.raises(oracledb.DatabaseError):
        async with db.registry.connection("broken"):
            pass
    assert broken_attempts == 1

    now += 900.0
    with pytest.raises(oracledb.DatabaseError):
        async with db.registry.connection("broken"):
            pass
    assert broken_attempts == 2
    db.registry.invalidate("broken")
    with pytest.raises(oracledb.DatabaseError):
        async with db.registry.connection("broken"):
            pass
    assert broken_attempts == 3
    async with db.connection() as conn:
        assert await one(conn, "select 1 n from dual") == {"n": 1}


async def test_cold_wave_sends_one_refused_login_and_opens_parallel_sessions_after_first(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert db.config.password_env is not None
    assert db.config.user != admin_args()["user"]
    wrong_file = tmp_path / "wrong-password"
    wrong_file.write_text("wrong-password-wave")
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    original = db.path.read_text()
    broken_entry = (
        original.replace("[databases.test]", "[databases.broken]")
        .replace(dsn, alternate)
        .replace(
            f'password_env = "{db.config.password_env}"',
            f'password_file = "{wrong_file}"',
        )
    )
    await db.registry.close()
    db.registry.settings.pool_max = 4
    db.path.write_text(original + broken_entry)

    broken_attempts = 0
    test_attempts = 0
    connect_async = oracledb.connect_async

    def counted_connect(*args: object, **kwargs: object):
        nonlocal broken_attempts, test_attempts
        if kwargs.get("dsn") == alternate:
            assert kwargs.get("user") == db.config.user
            assert kwargs.get("user") != admin_args()["user"]
            broken_attempts += 1
        elif kwargs.get("dsn") == dsn and kwargs.get("user") == db.config.user:
            test_attempts += 1
        return connect_async(*args, **kwargs)

    monkeypatch.setattr(oracledb, "connect_async", counted_connect)

    async def call_broken() -> None:
        async with db.registry.connection("broken"):
            pass

    outcomes = await asyncio.gather(*(call_broken() for _ in range(20)), return_exceptions=True)
    for outcome in outcomes:
        assert isinstance(outcome, oracledb.DatabaseError)
        assert getattr(outcome.args[0], "code", 0) == 1017
    assert broken_attempts == 1

    all_four_entered = asyncio.Event()
    entered = 0

    async def hold_session() -> None:
        nonlocal entered
        async with db.registry.connection("test") as conn:
            assert await one(conn, "select 1 n from dual") == {"n": 1}
            entered += 1
            if entered == 4:
                all_four_entered.set()
            await asyncio.wait_for(all_four_entered.wait(), db.registry.settings.connect_timeout)

    await asyncio.gather(*(hold_session() for _ in range(4)))
    assert entered == 4
    assert test_attempts == 4


async def test_failed_counts_probe_keeps_remembered_credential_refusal(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db.sql import identifier

    assert db.config.user != admin_args()["user"]
    ready = await db.registry.probe("test")
    assert ready.state == "ready"
    pool = await db.registry.pool("test")
    pool.close_idle()

    async with oracledb.connect_async(**admin_args()) as admin:
        await execute(admin, f"alter user {identifier(db.config.user)} account lock")
        try:
            attempts = 0
            connect_async = oracledb.connect_async

            def counted_connect(*args: object, **kwargs: object):
                nonlocal attempts
                if kwargs.get("user") == db.config.user:
                    assert kwargs.get("user") != admin_args()["user"]
                    attempts += 1
                return connect_async(*args, **kwargs)

            monkeypatch.setattr(oracledb, "connect_async", counted_connect)

            probed = await db.registry.probe("test", include_counts=True)
            assert probed.state == "unreachable"
            assert "ORA-28000" in (probed.error or "")
            assert attempts == 1

            for _ in range(3):
                with pytest.raises(oracledb.DatabaseError) as exc_info:
                    async with db.registry.connection("test"):
                        pass
                assert getattr(exc_info.value.args[0], "code", 0) == 28000
            assert attempts == 1
        finally:
            await execute(admin, f"alter user {identifier(db.config.user)} account unlock")


async def test_successful_login_forgets_refusal_for_aliases_with_same_credentials(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db.sql import identifier

    assert db.config.password_env is not None
    assert db.config.user != admin_args()["user"]
    original_password = os.environ[db.config.password_env]
    updated_password = "Updated_Shared_Password_9"
    password_file = tmp_path / "shared-password"
    password_file.write_text(updated_password)

    original = db.path.read_text()
    first_entry = original.replace("[databases.test]", "[databases.first]").replace(
        f'password_env = "{db.config.password_env}"',
        f'password_file = "{password_file}"',
    )
    second_entry = first_entry.replace("[databases.first]", "[databases.second]")
    await db.registry.close()
    db.path.write_text(first_entry + second_entry)

    attempts = 0
    connect_async = oracledb.connect_async

    def counted_connect(*args: object, **kwargs: object):
        nonlocal attempts
        if kwargs.get("user") == db.config.user:
            assert kwargs.get("user") != admin_args()["user"]
            attempts += 1
        return connect_async(*args, **kwargs)

    monkeypatch.setattr(oracledb, "connect_async", counted_connect)

    with pytest.raises(oracledb.DatabaseError) as exc_info:
        async with db.registry.connection("first"):
            pass
    assert getattr(exc_info.value.args[0], "code", 0) == 1017
    assert attempts == 1

    with pytest.raises(oracledb.DatabaseError) as exc_info:
        async with db.registry.connection("second"):
            pass
    assert getattr(exc_info.value.args[0], "code", 0) == 1017
    assert attempts == 1

    async with oracledb.connect_async(**admin_args()) as admin:
        await execute(
            admin, f'alter user {identifier(db.config.user)} identified by "{updated_password}"'
        )
        try:
            db.registry.invalidate("first")
            async with db.registry.connection("first") as conn:
                assert await one(conn, "select 1 n from dual") == {"n": 1}
            assert attempts == 2

            async with db.registry.connection("second") as conn:
                assert await one(conn, "select 1 n from dual") == {"n": 1}
            assert attempts == 2
        finally:
            await execute(
                admin,
                f'alter user {identifier(db.config.user)} identified by "{original_password}"',
            )


async def test_probe_failure_logging_deduplicates_by_kind_and_logs_recovery(
    db: Sandbox, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import socket

    from glm.db.sql import identifier

    assert db.config.password_env is not None
    assert db.config.user != admin_args()["user"]
    original_password = os.environ[db.config.password_env]
    probe_password = "Probe_Test_Password_9"
    wrong_file = tmp_path / "probe-password"
    wrong_file.write_text(probe_password)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    host_port, service = db.config.dsn.split("/", 1)
    target_host, target_port_str = host_port.rsplit(":", 1)
    target_port = int(target_port_str)

    original = db.path.read_text()
    probed_entry = (
        original.replace("[databases.test]", "[databases.probed]")
        .replace(db.config.dsn, f"127.0.0.1:{unused_port}/{service}")
        .replace(
            f'password_env = "{db.config.password_env}"',
            f'password_file = "{wrong_file}"',
        )
    )
    await db.registry.close()
    db.path.write_text(original + probed_entry)

    caplog.set_level(logging.DEBUG, logger="glm.db.registry")
    caplog.clear()

    for i in range(50):
        if i == 10:
            db.registry.invalidate("probed")
        info = await db.registry.probe("probed", force=True)
        assert info.state == "unreachable"
        assert "OperationalError" in (info.error or "")

    warnings = [
        r for r in caplog.records if r.name == "glm.db.registry" and r.levelno == logging.WARNING
    ]
    debugs = [
        r for r in caplog.records if r.name == "glm.db.registry" and r.levelno == logging.DEBUG
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert len(debugs) == 49
    assert all(r.exc_info is None for r in debugs)

    active_writers: set[asyncio.StreamWriter] = set()

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def handle_client(
        client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        up_reader, up_writer = await asyncio.open_connection(target_host, target_port)
        active_writers.update((client_writer, up_writer))
        await asyncio.gather(
            pipe(client_reader, up_writer),
            pipe(up_reader, client_writer),
            return_exceptions=True,
        )

    server = await asyncio.start_server(handle_client, "127.0.0.1", unused_port)
    async with oracledb.connect_async(**admin_args()) as admin:
        try:
            refused_first = await db.registry.probe("probed", force=True)
            refused_second = await db.registry.probe("probed", force=True)
            assert refused_first.state == "unreachable"
            assert "ORA-01017" in (refused_first.error or "")
            assert refused_second.state == "unreachable"
            assert "ORA-01017" in (refused_second.error or "")

            warnings = [
                r
                for r in caplog.records
                if r.name == "glm.db.registry" and r.levelno == logging.WARNING
            ]
            debugs = [
                r
                for r in caplog.records
                if r.name == "glm.db.registry" and r.levelno == logging.DEBUG
            ]
            assert len(warnings) == 2
            assert warnings[1].exc_info is not None
            assert len(debugs) == 50

            await execute(
                admin, f'alter user {identifier(db.config.user)} identified by "{probe_password}"'
            )
            db.registry.invalidate("probed")

            recovered = await db.registry.probe("probed", force=True)
            recovered_again = await db.registry.probe("probed", force=True)
            assert recovered.state == "ready"
            assert recovered_again.state == "ready"
            infos = [
                r
                for r in caplog.records
                if r.name == "glm.db.registry" and r.levelno == logging.INFO
            ]
            assert len(infos) == 1

            pool = await db.registry.pool("probed")
            pool.close_idle()
            await pool.wait_empty()
            server.close()
            await server.wait_closed()
            for writer in list(active_writers):
                writer.close()

            failed_after_recovery = await db.registry.probe("probed", force=True)
            failed_repeat = await db.registry.probe("probed", force=True)
            assert failed_after_recovery.state == "unreachable"
            assert failed_repeat.state == "unreachable"
            warnings = [
                r
                for r in caplog.records
                if r.name == "glm.db.registry" and r.levelno == logging.WARNING
            ]
            assert len(warnings) == 3

            db.path.write_text(
                (original + probed_entry).replace("quota_gb = 20", "quota_gb = 10", 1)
                if "probed" in original
                else original + probed_entry.replace("quota_gb = 20", "quota_gb = 10")
            )
            failed_after_config_change = await db.registry.probe("probed", force=True)
            assert failed_after_config_change.state == "unreachable"
            warnings = [
                r
                for r in caplog.records
                if r.name == "glm.db.registry" and r.levelno == logging.WARNING
            ]
            assert len(warnings) == 4
        finally:
            server.close()
            for writer in list(active_writers):
                writer.close()
            await execute(
                admin,
                f'alter user {identifier(db.config.user)} identified by "{original_password}"',
            )


# What a process does when it is told to stop while its database is still answering.
SHUTDOWN_UNDER_CALLS = """
import asyncio
import time

from glm.db.registry import DatabaseRegistry
from glm.db.sql import execute, one

SLEEP = "begin dbms_session.sleep(:n); end;"
JOIN = "select count(*) n from (select 1 from all_objects a, all_objects b where rownum <= :n)"


async def call(registry, kind):
    try:
        async with registry.connection("test") as conn:
            if kind == "sleeping":
                await execute(conn, SLEEP, {"n": 30})
            elif kind == "running":
                await one(conn, JOIN, {"n": 2_000_000_000})
            else:
                await one(conn, "select 1 from dual")
                await asyncio.sleep(3)
                await one(conn, "select 1 from dual")
        return kind + ":finished"
    except asyncio.CancelledError:
        return kind + ":cancelled"
    except Exception as exc:
        return kind + ":" + type(exc).__name__


async def main():
    registry = DatabaseRegistry()
    kinds = ("sleeping", "running", "idle")
    calls = [asyncio.create_task(call(registry, kind)) for kind in kinds]
    await asyncio.sleep(1.5)
    started = time.monotonic()
    await registry.close()
    print("closed", round(time.monotonic() - started, 1))
    print("calls", *await asyncio.gather(*calls))
    async with registry.connection("test") as conn:
        print("again", (await one(conn, "select 1 n from dual"))["n"])
    await registry.close()


asyncio.run(main())
"""


async def test_closing_pools_under_calls_in_flight_ends_the_calls(db: Sandbox) -> None:
    """Closing the pools ends the calls in flight first, and the process survives it.

    A child process, because the failure this guards against is a segmentation fault: that
    is how the driver's own pool ended when it was closed under a running statement.
    """
    # Stored procedures need an initialized notebook's write admission; otherwise
    # the restore fence correctly refuses the call before it can run.
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        SHUTDOWN_UNDER_CALLS,
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 60)
    assert process.returncode == 0, (process.returncode, stderr.decode()[-2000:])
    lines = dict(line.split(" ", 1) for line in stdout.decode().splitlines())
    # A statement that was running ends on the break; one the server does not interrupt is
    # ended here; a session that was only held refuses its next call. None of them completes,
    # and none of the callers is told it was cancelled: nobody cancelled them.
    assert lines["calls"].split() == [
        "sleeping:InterfaceError",
        "running:OperationalError",
        "idle:InterfaceError",
    ], lines
    assert float(lines["closed"]) < 6, lines
    assert lines["again"] == "1"


async def test_closed_fence_keeps_refusal_and_pool_caps_logins_at_four_and_cools_on_failure(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db import registry as registry_module
    from glm.db.sql import identifier

    assert db.config.password_env is not None
    assert db.config.user != admin_args()["user"]
    original_password = os.environ[db.config.password_env]
    updated_password = "Updated_A19c_Password_9"
    now = 1000.0
    monkeypatch.setattr(db.registry, "clock", lambda: now)

    pool = await db.registry.pool("test")
    pool.close_idle()
    await pool.wait_empty()
    ready = await db.registry.probe("test", force=True)
    assert ready.state == "ready"
    assert pool.opened == 1

    attempts = 0
    connect_async = oracledb.connect_async

    def counted_connect(*args: object, **kwargs: object):
        nonlocal attempts
        if kwargs.get("user") == db.config.user:
            assert kwargs.get("user") != admin_args()["user"]
            attempts += 1
        return connect_async(*args, **kwargs)

    monkeypatch.setattr(oracledb, "connect_async", counted_connect)

    async def call_test() -> None:
        async with db.registry.connection("test"):
            pass

    async with oracledb.connect_async(**admin_args()) as admin:
        try:
            await execute(
                admin, f'alter user {identifier(db.config.user)} identified by "{updated_password}"'
            )
            original_readable = registry_module.archive_fence.readable

            async def closed_fence_with_refusal(_conn: object) -> bool:
                with pytest.raises(oracledb.DatabaseError) as exc_info:
                    await call_test()
                assert getattr(exc_info.value.args[0], "code", 0) == 1017
                return False

            monkeypatch.setattr(
                registry_module.archive_fence, "readable", closed_fence_with_refusal
            )
            probed = await db.registry.probe("test", include_counts=True)
            monkeypatch.setattr(registry_module.archive_fence, "readable", original_readable)
            assert probed.state == "needs_migration"
            assert attempts == 1
            assert "test" in db.registry._credential_refusals

            with pytest.raises(oracledb.DatabaseError) as exc_info:
                await call_test()
            assert getattr(exc_info.value.args[0], "code", 0) == 1017
            assert attempts == 1

            await execute(
                admin,
                f"alter user {identifier(db.config.user)} "
                f'identified by "{original_password}" account unlock',
            )
            db.registry.invalidate("test")
            await db.registry.close()
            db.registry.settings.pool_max = 10

            async with db.registry.connection("test") as conn:
                assert await one(conn, "select 1 n from dual") == {"n": 1}
            pool = await db.registry.pool("test")
            pool.close_idle()
            await pool.wait_empty()
            assert pool.has_opened is True
            assert pool.opened == 0

            await execute(
                admin, f'alter user {identifier(db.config.user)} identified by "{updated_password}"'
            )
            attempts = 0
            outcomes = await asyncio.gather(
                *(call_test() for _ in range(20)), return_exceptions=True
            )
            assert 1 <= attempts <= 4
            assert pool.has_opened is False
            for outcome in outcomes:
                assert isinstance(outcome, oracledb.DatabaseError)
                assert getattr(outcome.args[0], "code", 0) == 1017

            now += 900.0
            attempts = 0
            later_outcomes = await asyncio.gather(
                *(call_test() for _ in range(20)), return_exceptions=True
            )
            assert attempts == 1
            for outcome in later_outcomes:
                assert isinstance(outcome, oracledb.DatabaseError)
                assert getattr(outcome.args[0], "code", 0) == 1017

            await execute(
                admin,
                f"alter user {identifier(db.config.user)} "
                f'identified by "{original_password}" account unlock',
            )
            db.registry.invalidate("test")
            await db.registry.close()
            db.registry.settings.pool_max = 10
            attempts = 0

            all_ten_entered = asyncio.Event()
            entered = 0

            async def hold_session() -> None:
                nonlocal entered
                async with db.registry.connection("test") as conn:
                    assert await one(conn, "select 1 n from dual") == {"n": 1}
                    entered += 1
                    if entered == 10:
                        all_ten_entered.set()
                    await asyncio.wait_for(
                        all_ten_entered.wait(), db.registry.settings.connect_timeout
                    )

            await asyncio.gather(*(hold_session() for _ in range(10)))
            assert entered == 10
            assert attempts == 10
        finally:
            await execute(
                admin,
                f"alter user {identifier(db.config.user)} "
                f'identified by "{original_password}" account unlock',
            )


async def test_migration_releases_session_budget_after_success_and_failed_login(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock session must never strand the next checkout or bootstrap."""
    reg = raw_db.registry
    reg.settings.pool_max = 2
    async with raw_db.connection() as conn:
        original = reg._session_init

        async def interrupted(session):
            await original(session)
            raise OSError("interrupted lock session setup")

        with monkeypatch.context() as patch:
            patch.setattr(reg, "_session_init", interrupted)
            with pytest.raises(OSError, match="interrupted lock session setup"):
                await migrations.migrate(conn, versions={1})
        async with asyncio.timeout(10):
            await migrations.migrate(conn, versions={1})
            assert await migrations.migrate(conn, versions={1}) == []
            async with raw_db.connection() as other:
                assert await one(other, "select 1 n from dual") == {"n": 1}
