"""Same-SCN retries at the real Oracle cursor boundary."""
# ruff: noqa: F811

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import oracledb
import pytest
from archive_support import (
    FAST,
    data_tables,
    table_snapshot,
    target,  # noqa: F401
    without_import_origins,
)
from conftest import Sandbox
from test_archive_interrupt import seed_passages

from glm.archive import export as exporter
from glm.archive.errors import SnapshotTooOld
from glm.archive.restore import restore_file, verify_file
from glm.db.sql import error_code, execute, one, rows
from glm.store import archive as store


@pytest.fixture
async def refusal(db: Sandbox) -> oracledb.Error:
    """Capture Oracle's own ORA-01466, from an SCN preceding a table's creation."""
    async with db.connection() as conn:
        scn, _ = await store.snapshot(conn)
        await execute(conn, "create table retry_refusal (id number) segment creation immediate")
        try:
            with pytest.raises(oracledb.Error) as caught:
                await one(conn, "select * from retry_refusal as of scn :scn", {"scn": scn})
            assert error_code(caught.value) == 1466
            return caught.value
        finally:
            await execute(conn, "drop table retry_refusal purge")


def snapshots(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []
    original = store.snapshot

    async def snapshot(conn: Any, **kwargs: Any) -> tuple[int, Any]:
        result = await original(conn, **kwargs)
        seen.append(result[0])
        return result

    monkeypatch.setattr(store, "snapshot", snapshot)
    return seen


def fast_acquisition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip acquisition backoff, preserving the real clock's DDL-settling wait."""

    async def no_wait(_: float) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(exporter, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": no_wait}))
    if hasattr(store, "FLASHBACK_RETRY_DELAYS"):
        monkeypatch.setattr(store, "FLASHBACK_RETRY_DELAYS", (0.0,) * 4)


def inject(
    monkeypatch: pytest.MonkeyPatch,
    error: oracledb.Error,
    refuse: Callable[[oracledb.AsyncCursor, str], bool],
    actual: list[tuple[str, dict[str, Any]]] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Wrap only execute; successful executes and all fetching still use Oracle."""
    original = oracledb.AsyncCursor.execute
    refused: list[tuple[str, dict[str, Any]]] = []
    pending: dict[oracledb.AsyncCursor, tuple[str, dict[str, Any]]] = {}

    async def wrapped(cursor: oracledb.AsyncCursor, sql: str, binds: Any = None, **kw: Any) -> Any:
        if " as of scn " in sql.lower():
            values = dict(binds or {})
            previous = pending.pop(cursor, None)
            if previous is not None:
                # Any retry on this cursor must preserve both the SQL and every bind.
                assert (sql, values) == previous
            if refuse(cursor, sql):
                refused.append((sql, values))
                pending[cursor] = (sql, values)
                raise error
        try:
            return await original(cursor, sql, binds, **kw)
        except oracledb.Error as exc:
            if " as of scn " in sql.lower() and error_code(exc) == 1466:
                if actual is not None:
                    actual.append((sql, dict(binds or {})))
                pending[cursor] = (sql, dict(binds or {}))
            raise

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", wrapped)
    return refused


def table_in(sql: str) -> str:
    found = re.search(r"\bfrom (\w+) as of scn", sql, re.IGNORECASE)
    assert found is not None, sql
    return found[1].upper()


async def test_first_execute_of_every_planned_table(
    db: Sandbox,
    target: Sandbox,
    refusal: oracledb.Error,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1: more than twenty one-off table refusals must consume only one snapshot."""
    await seed_passages(db, 2, 7)
    baseline = tmp_path / "baseline.glma"
    clean = await exporter.export_file(db.registry, db.slug, baseline, settings=FAST)
    before = verify_file(baseline)
    restored = await restore_file(db.registry, target.slug, baseline, settings=FAST)
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        expected = {name: await table_snapshot(conn, name) for name in await data_tables(conn)}

    planned = {t["name"] for t in before["tables"] if not t.get("omitted")}
    assert len(planned) > 20
    seen: set[str] = set()

    def first_read(_: oracledb.AsyncCursor, sql: str) -> bool:
        table = table_in(sql)
        if table not in planned or table in seen:
            return False
        seen.add(table)
        return True

    path = tmp_path / "retried.glma"
    actual: list[tuple[str, dict[str, Any]]] = []
    with monkeypatch.context() as patch:
        fast_acquisition(patch)
        taken = snapshots(patch)
        refused = inject(patch, refusal, first_read, actual)
        result = await exporter.export_file(db.registry, db.slug, path, settings=FAST)
    assert len(taken) == 1
    assert seen == planned
    assert len(refused) == len(planned)
    assert result["calls"]["flashback_retries"] == len(refused) + len(actual)
    assert {b["scn"] for _, b in refused} == {result["snapshot"]["scn"]}
    assert result["calls"]["statements"] - result["calls"]["flashback_retries"] == (
        clean["calls"]["statements"] - clean["calls"].get("flashback_retries", 0)
    )
    assert result["calls"]["total"] == sum(
        result["calls"][k] for k in ("statements", "lob_calls", "fetches", "commits")
    )
    after = verify_file(path)
    for name, contents in before["contents"].items():
        if name != "AUDIT_LOG":  # the intervening export adds two audit rows
            assert after["contents"][name] == contents, name
    async with db.connection() as conn:
        audit = await one(
            conn,
            "select detail from audit_log where action='archive.exported' "
            "order by id desc fetch first 1 rows only",
        )
        assert audit is not None and audit["detail"]["calls"] == result["calls"]
    restored = await restore_file(
        db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
    )
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        book_columns = (await store.dictionary(conn))["NOTEBOOK"].columns
        settings_index = next(i for i, c in enumerate(book_columns) if c.name == "SETTINGS")
        for name, values in expected.items():
            if name != "AUDIT_LOG":
                actual = await table_snapshot(conn, name)
                if name == "NOTEBOOK":
                    actual = without_import_origins(actual, settings_index)
                    values = without_import_origins(values, settings_index)
                assert actual == values, name
        audit_rows = await rows(conn, "select action from audit_log")
        assert len(audit_rows) == len(expected["AUDIT_LOG"]) + 2
        assert sum(r["action"] == "archive.export_started" for r in audit_rows) == 1
        assert sum(r["action"] == "archive.exported" for r in audit_rows) == 1


@pytest.mark.parametrize("persistent", [False, True])
async def test_refusal_exhausts_same_scn_bound(
    db: Sandbox,
    refusal: oracledb.Error,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persistent: bool,
) -> None:
    """T2: exhaustion retakes the snapshot; twenty persistently refused snapshots fail."""
    fast_acquisition(monkeypatch)
    taken = snapshots(monkeypatch)
    attempts = 0
    bound = len(store.FLASHBACK_RETRY_DELAYS) + 1

    def refuse(cursor: oracledb.AsyncCursor, sql: str) -> bool:
        nonlocal attempts
        if cursor.arraysize == 1 and table_in(sql) == "NOTEBOOK":
            attempts += 1
            return persistent or attempts <= bound
        return False

    actual: list[tuple[str, dict[str, Any]]] = []
    refused = inject(monkeypatch, refusal, refuse, actual)
    path = tmp_path / "bound.glma"
    if persistent:
        with pytest.raises(SnapshotTooOld, match="The notebook schema kept changing"):
            await exporter.export_file(db.registry, db.slug, path, settings=FAST)
        assert len(taken) == 20
        assert len(refused) == 20 * bound
        assert not path.exists() and not await asyncio.to_thread(
            lambda: list(tmp_path.glob("*.partial"))
        )
    else:
        result = await exporter.export_file(db.registry, db.slug, path, settings=FAST)
        assert len(taken) == 2 and taken[0] != taken[1]
        assert len(refused) == bound
        assert result["calls"]["flashback_retries"] == bound - 1 + len(actual)
        assert result["verified"]


@pytest.mark.parametrize("persistent", [False, True])
async def test_first_data_execute_after_probe(
    db: Sandbox,
    target: Sandbox,
    refusal: oracledb.Error,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persistent: bool,
) -> None:
    """T3: retry before any data rows, or discard the archive if the refusal persists."""
    await seed_passages(db, 2, 7)
    async with db.connection() as conn:
        expected = await table_snapshot(conn, "CHUNKS")
    settings = FAST.model_copy(update={"fetch_rows": 10})
    taken = snapshots(monkeypatch)
    fast_acquisition(monkeypatch)
    attempts = 0

    def refuse(cursor: oracledb.AsyncCursor, sql: str) -> bool:
        nonlocal attempts
        if cursor.arraysize == 10 and table_in(sql) == "CHUNKS":
            attempts += 1
            return persistent or attempts == 1
        return False

    actual: list[tuple[str, dict[str, Any]]] = []
    inject(monkeypatch, refusal, refuse, actual)
    path = tmp_path / "data.glma"
    if persistent:
        with pytest.raises(SnapshotTooOld, match="No archive was produced"):
            await exporter.export_file(db.registry, db.slug, path, settings=settings)
        assert len(taken) == 1
        assert attempts == len(store.FLASHBACK_RETRY_DELAYS) + 1
        assert not path.exists() and not await asyncio.to_thread(
            lambda: list(tmp_path.glob("*.partial"))
        )
        return
    result = await exporter.export_file(db.registry, db.slug, path, settings=settings)
    assert len(taken) == 1 and attempts >= 2
    assert result["calls"]["flashback_retries"] == 1 + len(actual)
    assert verify_file(path)["contents"]["CHUNKS"]["rows"] == len(expected) == 14
    restored = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert restored["verification"]["ok"]
    async with target.connection() as conn:
        assert await table_snapshot(conn, "CHUNKS") == expected


async def test_header_reads_retry_at_same_snapshot(
    db: Sandbox, refusal: oracledb.Error, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T4: all four metadata/count statements use the same retry path."""
    taken = snapshots(monkeypatch)
    seen: set[str] = set()

    def refuse(cursor: oracledb.AsyncCursor, sql: str) -> bool:
        if cursor.arraysize in (1, FAST.fetch_rows):
            return False
        if sql in seen:
            return False
        seen.add(sql)
        return True

    actual: list[tuple[str, dict[str, Any]]] = []
    refused = inject(monkeypatch, refusal, refuse, actual)
    result = await exporter.export_file(
        db.registry, db.slug, tmp_path / "header.glma", settings=FAST
    )
    assert len(taken) == 1 and len(refused) == 4
    assert result["calls"]["flashback_retries"] == 4 + len(actual)
    assert {table_in(s) for s in seen if "union all" not in s} == {
        "NOTEBOOK",
        "SCHEMA_MIGRATIONS",
        "EMBEDDING_SETS",
    }
    assert sum("union all" in s for s in seen) == 1
    assert {b["scn"] for _, b in refused} == {taken[0]}
    assert result["verified"]


@pytest.mark.parametrize("code", [1555, 8180, 8181, 8176, 30052])
@pytest.mark.parametrize("phase", ["embedding_sets", "data"])
async def test_true_snapshot_errors_are_not_retried(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, phase: str
) -> None:
    """T5: non-1466 errors retake acquisition snapshots, but never retry at the same SCN."""
    async with db.connection() as conn:
        with pytest.raises(oracledb.Error) as caught:
            await execute(
                conn, f"declare e exception; pragma exception_init(e,-{code}); begin raise e; end;"
            )
        assert error_code(caught.value) == code
    taken = snapshots(monkeypatch)
    calls = store.Calls()
    retries_before_error: list[int] = []
    embedding_executions: list[tuple[int, int]] = []

    def refuse(cursor: oracledb.AsyncCursor, sql: str) -> bool:
        if phase == "data":
            chosen = cursor.arraysize == FAST.fetch_rows and table_in(sql) == "NOTEBOOK"
        else:
            chosen = "from embedding_sets as of scn" in sql.lower() and "order by id" in sql.lower()
            if chosen:
                embedding_executions.append((len(taken), calls.flashback_retries))
                chosen = len(embedding_executions) == 1
        if chosen:
            retries_before_error.append(calls.flashback_retries)
        return chosen

    refused = inject(monkeypatch, caught.value, refuse)
    if phase == "embedding_sets":
        path = tmp_path / "retaken.glma"
        data = bytearray()
        async for chunk in exporter.export_stream(db.registry, db.slug, settings=FAST, calls=calls):
            data.extend(chunk)
        await asyncio.to_thread(path.write_bytes, data)
        manifest = await asyncio.to_thread(verify_file, path)
        assert len(taken) == 2 and taken[0] != taken[1]
        assert len(refused) == len(retries_before_error) == 1
        assert refused[0][1]["scn"] == taken[0]
        assert manifest["snapshot"]["scn"] == taken[1]
        assert embedding_executions[:2] == [
            (1, retries_before_error[0]),
            (2, retries_before_error[0]),
        ]
        return
    path = tmp_path / "lost.glma"
    with pytest.raises(SnapshotTooOld, match=f"ORA-{code:05d}"):
        async for _ in exporter.export_stream(db.registry, db.slug, settings=FAST, calls=calls):
            pass
    assert len(taken) == len(refused) == 1
    assert retries_before_error == [calls.flashback_retries]
    with pytest.raises(SnapshotTooOld, match="No archive was produced"):
        await exporter.export_file(db.registry, db.slug, path, settings=FAST)
    assert not path.exists() and not await asyncio.to_thread(
        lambda: list(tmp_path.glob("*.partial"))
    )


async def test_fetch_refusal_never_replays_yielded_rows(
    db: Sandbox, refusal: oracledb.Error, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_passages(db, 1, 7)
    original = oracledb.AsyncCursor.fetchmany
    batches = 0

    async def fetchmany(cursor: oracledb.AsyncCursor, size: int) -> Any:
        nonlocal batches
        batches += 1
        if batches == 2:
            raise refusal
        return await original(cursor, size)

    async with db.connection() as conn:
        scn, _ = await store.snapshot(conn)
        calls = store.Calls()
        monkeypatch.setattr(oracledb.AsyncCursor, "fetchmany", fetchmany)
        found = []
        statements_at_yield = 0
        with pytest.raises(oracledb.Error) as caught:
            async for values in store.read_table(
                conn,
                "CHUNKS",
                [store.ReadColumn("ID", "text")],
                scn=scn,
                inline_limit=1024,
                fetch_rows=2,
                calls=calls,
            ):
                statements_at_yield = calls.statements
                found.append(values)
        assert error_code(caught.value) == 1466
        assert len(found) == 2 and batches == 2
        assert calls.statements == statements_at_yield == 1 + calls.flashback_retries
