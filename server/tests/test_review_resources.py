import asyncio
import hashlib
import io
import os
import secrets
import sys
import tempfile
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import oracledb
import pytest
from conftest import admin_args, sweep_stale

from glm.config import Settings
from glm.db import models
from glm.db.lifecycle import bootstrap
from glm.db.registry import DatabaseConfig
from glm.db.sql import Connection, execute, identifier, one
from glm.store import blobs


async def test_spool_cleanup(
    conn: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "private-spool"
    monkeypatch.setenv("GLM_SPOOL_DIR", str(directory))
    opened: list[Any] = []
    temporary = tempfile.TemporaryFile

    def track(*args: Any, **kwargs: Any) -> Any:
        file = temporary(*args, **kwargs)
        opened.append(file)
        return file

    monkeypatch.setattr(tempfile, "TemporaryFile", track)
    await blobs.put(conn, b"successful upload")
    assert directory.stat().st_mode & 0o777 == 0o700
    assert all(file.closed for file in opened)
    assert not list(directory.iterdir())

    async def broken() -> AsyncIterator[bytes]:
        yield b"partial upload"
        raise ValueError("upload failed")

    with pytest.raises(ValueError, match="upload failed"):
        await blobs.put(conn, broken())
    started = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        yield b"partial cancellation"
        started.set()
        await asyncio.sleep(20)

    task = asyncio.create_task(blobs.put(conn, stalled()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(file.closed for file in opened)
    assert not list(directory.iterdir())
    assert await one(conn, "select count(*) n from blobs") == {"n": 1}


async def test_harness_live_schemas_survive_concurrent_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two separate processes hold real sessions; even an age-zero sweep must skip them."""
    secret_env = "GLM_GUARD_TEST_PASSWORD"
    monkeypatch.setenv(secret_env, secrets.token_urlsafe(32))
    names = ["GLMT_" + secrets.token_hex(12).upper() for _ in range(2)]
    created: list[str] = []
    children: list[asyncio.subprocess.Process] = []
    script = """import asyncio, os, sys, oracledb
async def main():
    async with oracledb.connect_async(dsn=os.environ['GLM_TEST_ADMIN_DSN'],
        user=os.environ['GLM_GUARD_TEST_USER'], password=os.environ['GLM_GUARD_TEST_PASSWORD']):
        print('ready', flush=True)
        await asyncio.to_thread(sys.stdin.read)
asyncio.run(main())
"""
    try:
        for name in names:
            await bootstrap(
                DatabaseConfig(dsn=admin_args()["dsn"], user=name, password_env=secret_env),
                admin_args()["user"],
                admin_args()["password"],
            )
            created.append(name)
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                script,
                env={**os.environ, "GLM_GUARD_TEST_USER": name},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            children.append(child)
            assert child.stdout
            assert await asyncio.wait_for(child.stdout.readline(), 3) == b"ready\n"
        async with oracledb.connect_async(**admin_args()) as admin:
            for name in names:
                assert await sweep_stale(admin, minimum_age_hours=0, only_username=name) == []
        for child in children:
            assert child.stdin
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 3) == 0
        async with oracledb.connect_async(**admin_args()) as admin:
            for name in names:
                assert await sweep_stale(admin, minimum_age_hours=0, only_username=name) == [name]
                created.remove(name)
    finally:
        for child in children:
            if child.returncode is None:
                child.terminate()
                await child.wait()
        async with oracledb.connect_async(**admin_args()) as admin:
            for name in created:
                await execute(admin, f"drop user {identifier(name)} cascade")


async def test_model_download_cache_and_hash_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise download/unzip/cache with a local HTTP fixture; no cloud requests."""
    data = b"immutable test model data" * 100
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("models/model.onnx", data)
    body = archive.getvalue()
    hits: list[int] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        hits.append(1)
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(models, "MODEL_URL", f"http://127.0.0.1:{port}/model.zip")
    monkeypatch.setattr(models, "MODEL_SHA256", hashlib.sha256(data).hexdigest())
    settings = Settings(onnx_model_path=None, model_cache=tmp_path / "cache")
    try:
        path = await models.fetch(settings)
        assert path.read_bytes() == data
        assert await models.fetch(settings) == path and len(hits) == 1
        path.unlink()
        monkeypatch.setattr(models, "MODEL_SHA256", "0" * 64)
        with pytest.raises(ValueError, match="SHA-256"):
            await models.fetch(settings)
        assert not list(settings.model_cache.iterdir())
    finally:
        server.close()
        await server.wait_closed()


async def test_cold_connect_timeout_and_pool_shutdown(tmp_path: Path) -> None:
    from glm.db.registry import DatabaseRegistry

    writers: list[asyncio.StreamWriter] = []

    def blackhole(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)

    server = await asyncio.start_server(blackhole, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    path = tmp_path / "databases.toml"
    path.write_text(
        f'[databases.stalled]\ndsn="127.0.0.1:{port}/absent"\nuser="X"\npassword="unused"\n'
    )
    reg = DatabaseRegistry(Settings(databases_file=path, connect_timeout=0.2, query_timeout=0.2))
    try:
        info = await asyncio.wait_for(reg.probe("stalled"), 1)
        assert info.state == "unreachable"
        for _ in range(100):
            if "stalled" not in reg._pools:
                break
            await asyncio.sleep(0.01)
        assert "stalled" not in reg._pools
        await asyncio.wait_for(reg.close(), 1)
    finally:
        server.close()
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        await server.wait_closed()
        await reg.close()
