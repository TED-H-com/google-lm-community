"""A retention race must not announce a successful download of missing bytes."""

import asyncio

import anyio
import pytest
from conftest import Sandbox
from test_api_exposure import OWNER, client_for

from glm.api.app import create_app
from glm.api.routers.sources import _RawResponse
from glm.db.sql import execute, transaction
from glm.dto import SourceCreate
from glm.store import blobs, ingestion, sources


async def expired_original(db: Sandbox, data: bytes) -> str:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="url", title="Historical original"))
        original = await blobs.put(conn, data, "text/plain")
        await sources.add_version(
            conn, source.id, "Historical text", [], raw_sha256=original.sha256
        )
        await sources.add_version(conn, source.id, "Current text", [])
        await execute(conn, "update source_versions set created_at=systimestamp-interval '90' day")
    return source.id


async def release_original(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        result = await ingestion.maintain_originals_batch(conn, 30)
        assert result["versions_released"] == 1


@pytest.mark.parametrize("range_header", [None, "bytes=2-5"])
async def test_retention_before_stream_start_returns_complete_410(
    db: Sandbox, monkeypatch, range_header: str | None
):
    source = await expired_original(db, b"Historical bytes")
    original_stream = blobs.stream

    async def raced_stream(*args, **kwargs):
        await release_original(db)
        async for part in original_stream(*args, **kwargs):
            yield part

    monkeypatch.setattr(blobs, "stream", raced_stream)
    async with client_for(db) as client:
        response = await client.get(
            f"/api/v1/notebooks/test/sources/{source}/raw?version=1",
            headers={**OWNER, **({"Range": range_header} if range_header else {})},
        )
    assert response.status_code == 410
    assert response.json()["code"] == "source_raw_released"
    assert int(response.headers["content-length"]) == len(response.content)


async def test_retention_after_stream_open_preserves_snapshot_bytes(db: Sandbox, monkeypatch):
    data = b"Historical bytes\n" * 140000
    source = await expired_original(db, data)
    original_stream = blobs.stream
    released = False

    async def raced_stream(*args, **kwargs):
        nonlocal released
        async for part in original_stream(*args, **kwargs):
            yield part
            if not released:
                await release_original(db)
                released = True

    monkeypatch.setattr(blobs, "stream", raced_stream)
    async with client_for(db) as client:
        response = await client.get(
            f"/api/v1/notebooks/test/sources/{source}/raw?version=1", headers=OWNER
        )
    assert released and response.status_code == 200
    assert response.content == data


async def test_download_cancellation_closes_primed_original():
    closed = False

    async def data():
        nonlocal closed
        try:
            yield b"first"
            yield b"second"
        finally:
            closed = True

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _RawResponse(data())({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert closed


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_outer_cancellation_returns_real_oracle_download_session(db: Sandbox, spec_version):
    source = await expired_original(db, b"streamed evidence\n" * 140000)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    pool = await db.registry.pool(db.slug)
    sent_body = False

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    with anyio.fail_after(10), anyio.CancelScope() as cancellation:

        async def send(message):
            nonlocal sent_body
            if message["type"] == "http.response.body" and message.get("body"):
                sent_body = True
                cancellation.cancel()
                await asyncio.sleep(0)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": spec_version},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": f"/api/v1/notebooks/test/sources/{source}/raw",
                "query_string": b"version=1",
                "headers": [],
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            },
            receive,
            send,
        )
    assert sent_body and pool.busy == 0
    async with db.connection() as conn:
        await conn.ping()
    assert pool.busy == 0
