# ruff: noqa: F811
"""Gate-scale fidelity and real driver deadline observations for bulk operations."""

import io
from pathlib import Path

import httpx
import oracledb
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox
from test_joplin import client  # noqa: F401

from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db import migrations
from glm.db.sql import transaction
from glm.store import blobs
from glm.store import joplin as joplin_store


async def test_blob_publication_budget_and_archive_fidelity(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_BLOB_CALL_SECONDS", "123")
    observed = []
    original = oracledb.AsyncCursor.execute

    async def counted(cursor, statement, *args, **kwargs):
        if statement.lower().startswith("insert into blobs"):
            observed.append(cursor.connection.call_timeout)
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    payload = ("bulk 原始資料 😀𠮷\n" * 100_000).encode()
    async with db.connection() as conn, transaction(conn):
        before = conn.call_timeout
        saved = await blobs.put(conn, payload)
        assert conn.call_timeout == before
    assert observed == [123_000]
    path = tmp_path / "bulk.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]
    async with target.connection() as conn:
        assert await blobs.get(conn, saved.sha256) == payload
    assert (await db.registry.pool(db.slug)).busy == 0
    assert (await db.registry.pool(target.slug)).busy == 0


async def test_joplin_prepared_blob_and_failed_listing(
    client: httpx.AsyncClient, db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_BLOB_CALL_SECONDS", "123")
    original_execute = oracledb.AsyncCursor.execute
    observed = []

    async def counted(cursor, statement, *args, **kwargs):
        if statement.lower().startswith("insert into blobs"):
            observed.append(cursor.connection.call_timeout)
        return await original_execute(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    payload = b"complete original data" * 100_000
    response = await client.put("/dav/test/.resource/bulk", content=payload)
    assert response.status_code == 201, response.text
    assert observed == [123_000]
    async with db.connection() as conn:
        assert conn.call_timeout == int(db.registry.settings.query_timeout * 1000)
        output = io.BytesIO()
        assert await joplin_store.download(conn, ".resource/bulk", output, None)
        assert output.getvalue() == payload
    original = joplin_store.listing

    async def failed(*args, **kwargs):
        async for row in original(*args, **kwargs):
            yield row
            raise joplin_store.TargetUnavailable("interrupted")

    monkeypatch.setattr(joplin_store, "listing", failed)
    response = await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    assert response.status_code == 503 and b"multistatus" not in response.content
    assert (await db.registry.pool(db.slug)).busy == 0


async def test_migration_budget_restored_after_failure(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_MIGRATION_CALL_SECONDS", "123")
    (tmp_path / "999_deadline_test.sql").write_text(
        "create table ops_deadline (id number)\n-- statement\ncreate table ops_deadline (id number)"
    )
    observed = []
    original = oracledb.AsyncCursor.execute

    async def counted(cursor, statement, *args, **kwargs):
        if statement.startswith("create table ops_deadline"):
            observed.append(cursor.connection.call_timeout)
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    async with db.connection() as conn:
        before = conn.call_timeout
        with pytest.raises(oracledb.DatabaseError, match="ORA-00955"):
            await migrations.migrate(conn, tmp_path)
        assert conn.call_timeout == before
    assert observed == [123_000, 123_000]
    assert (await db.registry.pool(db.slug)).busy == 0
