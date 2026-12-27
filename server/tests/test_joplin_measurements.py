# ruff: noqa: F811 -- pytest fixtures imported from the protocol module
import asyncio
import hashlib
import time
import tracemalloc
from typing import Any

import httpx
import oracledb
import pytest
from conftest import Sandbox, present
from test_joplin import client  # noqa: F401

from glm.db.sql import executemany, one, transaction
from glm.joplin.io import spool
from glm.store import joplin as store


@pytest.mark.measure
async def test_listing_10000(client: httpx.AsyncClient, db: Sandbox, monkeypatch) -> None:
    # Bulk fixture creation is deliberately outside the production writer, to isolate listing cost.
    async with db.connection() as conn, transaction(conn):
        await executemany(
            conn,
            """insert into joplin_files(path,parent_path,data,sha256,byte_size,mtime_s,seq)
            values(:p,'/',:data,:sha,:n,1000,:s)""",
            [
                {"p": f"{n:032x}.md", "data": b"benchmark", "sha": "0" * 64, "n": 9, "s": n + 1}
                for n in range(10000)
            ],
        )
    calls = []
    original = oracledb.AsyncCursor.execute

    async def counted(cursor: Any, sql: str, *args: Any, **kwargs: Any):
        calls.append(sql)
        return await original(cursor, sql, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    async with db.connection() as conn:
        calls.clear()
        start = time.perf_counter()
        entries = [row async for row in store.listing(conn, "", None)]
        elapsed = time.perf_counter() - start
        assert len(entries) == 10001 and len(calls) == 1
        print(f"LISTING 10000 items: {elapsed:.4f}s; 1 SQL statement")
    start = time.perf_counter()
    result = await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    elapsed = time.perf_counter() - start
    assert result.status_code == 207 and result.content.count(b"<d:response>") == 10002
    print(f"PROPFIND 10000 items: {elapsed:.4f}s; {len(result.content)} bytes")


@pytest.mark.measure
async def test_100mb_stream_and_failed_listing(
    client: httpx.AsyncClient, db: Sandbox, monkeypatch
) -> None:
    # The source iterator never constructs the full 100 MiB payload.
    block = b"0123456789abcdef" * 65536

    async def pieces():
        for _ in range(100):
            yield block

    tracemalloc.start()
    result = await client.put("/dav/test/.resource/large", content=pieces())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result.status_code == 201, result.text
    assert peak < 25 * 1024 * 1024
    digest = hashlib.sha256()
    for _ in range(100):
        digest.update(block)
    with spool() as output:
        async with db.connection() as conn:
            found = await store.download(conn, ".resource/large", output, None)
        assert found and found["byte_size"] == 100 * 1024 * 1024
        actual = hashlib.sha256()
        while part := output.read(1024 * 1024):
            actual.update(part)
        assert actual.hexdigest() == digest.hexdigest()
    print(
        f"100 MiB upload Python peak: {peak / 1024 / 1024:.2f} MiB; streamed download hash matched"
    )
    # Failure while materializing a listing must send an error before any 207 bytes.
    original = store.listing

    async def failed(*args, **kwargs):
        async for item in original(*args, **kwargs):
            yield item
            raise store.TargetUnavailable("simulated read interruption")

    monkeypatch.setattr(store, "listing", failed)
    response = await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    assert response.status_code == 503 and b"multistatus" not in response.content


async def test_clock_lock_held_until_commit(db: Sandbox) -> None:
    import io

    from glm.joplin import management
    from glm.joplin.format import serialize

    async with db.connection() as conn, transaction(conn):
        await management.enable(conn, db.slug, "http://test")
    first_committed = asyncio.Event()
    started = asyncio.Event()
    values = []

    async def first():
        async with db.connection() as conn, transaction(conn):
            value = await store.put(
                conn, "a" * 32 + ".md", io.BytesIO(serialize("a" * 32, 1, "A")), "joplin:test"
            )
            started.set()
            await asyncio.sleep(0.15)
        values.append(value)
        first_committed.set()

    async def second():
        await started.wait()
        async with db.connection() as conn, transaction(conn):
            value = await store.put(
                conn, "b" * 32 + ".md", io.BytesIO(serialize("b" * 32, 1, "B")), "joplin:test"
            )
            assert await store.get_bytes(conn, "a" * 32 + ".md") is not None
        values.append(value)

    await asyncio.gather(first(), second())
    assert values[1]["seq"] > values[0]["seq"] and values[1]["mtime_s"] >= values[0]["mtime_s"]
    async with db.connection() as conn:
        assert (
            present(await one(conn, "select count(*) n from joplin_files where deleted=0"))["n"]
            == 3
        )


async def test_attachment_staging_obeys_publication_lock_order(db: Sandbox) -> None:
    import io

    from glm.joplin import management
    from glm.store import blobs

    async with db.connection() as conn, transaction(conn):
        await management.enable(conn, db.slug, "http://test")
    content = b"same bytes arriving from a note and resource"

    async def attachment():
        async with db.connection() as conn, transaction(conn):
            await store.put(conn, ".resource/concurrent", io.BytesIO(content), "joplin:test")

    pending = None
    try:
        async with db.connection() as conn, transaction(conn):
            await store.state(conn, lock=True)
            pending = asyncio.create_task(attachment())
            await asyncio.sleep(0.1)
            assert not pending.done()
            # A resource staged before clock acquisition must not own a blobs row lock.
            blob = await asyncio.wait_for(blobs.put(conn, content), 1)
        await asyncio.wait_for(pending, 5)
        async with db.connection() as conn:
            assert await blobs.get(conn, blob.sha256) == content
    finally:
        if pending and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
