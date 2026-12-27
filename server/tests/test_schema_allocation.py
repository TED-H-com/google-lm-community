"""Schema setup must pay for empty-table segments before a user's first write."""

import time
from typing import Any

import oracledb
import pytest
from conftest import Sandbox

from glm.db import lifecycle
from glm.db.sql import one, rows
from glm.dto import SourceCreate
from glm.store import sources


async def test_initialize_allocates_before_first_user_write(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify an override without shortening the real initialization budget under load.
    monkeypatch.setenv("GLM_MIGRATION_CALL_SECONDS", "601")
    observed = []
    original = oracledb.AsyncCursor.execute

    async def counted(
        cursor: oracledb.AsyncCursor, statement: str, *args: Any, **kwargs: Any
    ) -> Any:
        if statement.lower().startswith(("insert into notebook", "insert into embedding_sets")):
            observed.append(cursor.connection.call_timeout)
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    started = time.monotonic()
    await lifecycle.initialize(raw_db.registry, raw_db.slug, "Allocation probe", "fake")
    initialized = time.monotonic() - started
    async with raw_db.connection() as conn:
        tables = await rows(
            conn,
            "select table_name,segment_created from user_tables "
            "where table_name in ('NOTEBOOK','SOURCES','JOBS') order by table_name",
        )
        before = await one(conn, "select sum(bytes) bytes from user_segments")
        started = time.monotonic()
        source = await sources.create(conn, SourceCreate(kind="note", title="First source 😀𠮷"))
        await conn.commit()
        written = time.monotonic() - started
        after = await one(conn, "select sum(bytes) bytes from user_segments")
        assert (await sources.get(conn, source.id)) == source
        assert conn.call_timeout == int(raw_db.registry.settings.query_timeout * 1000)
    print(
        f"initialize={initialized:.3f}s first_write={written:.3f}s "
        f"segments_before={before} segments_after={after} tables={tables}"
    )
    assert tables == [
        {"table_name": name, "segment_created": "YES"} for name in ("JOBS", "NOTEBOOK", "SOURCES")
    ]
    assert observed == [601_000, 601_000]
