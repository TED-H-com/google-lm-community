import asyncio
import errno
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from conftest import Sandbox

from glm.api.errors import APIError
from glm.db.sql import one, transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.store import blobs, ingestion


async def test_stream_create_reads_and_checks_limit_before_taking_notebook_lock(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = asyncio.Event()
    resume = asyncio.Event()

    async def slow_source() -> AsyncIterator[bytes]:
        yield b"first chunk "
        reading.set()
        await resume.wait()
        yield b"last chunk"

    holder_conn = None

    async def create() -> dict:
        nonlocal holder_conn
        async with db.connection() as conn, transaction(conn):
            holder_conn = conn
            return await service.create(
                conn,
                SourceCreate(kind="file", title="slow.txt", media_type="text/plain"),
                slow_source(),
            )

    task = asyncio.create_task(create())
    try:
        await asyncio.wait_for(reading.wait(), 10)
        async with db.connection() as probe, transaction(probe):
            assert await one(probe, "select id from notebook for update nowait") is not None
        assert holder_conn is not None
        assert not holder_conn.transaction_in_progress
    finally:
        resume.set()
        created = await asyncio.wait_for(task, 10)

    source_id = created["source"]["id"]
    async with db.connection() as conn, transaction(conn):
        raw = await ingestion.raw_info(conn, source_id, None)
        assert await blobs.get(conn, raw["raw_sha256"]) == b"first chunk last chunk"
        dup = await service.create(
            conn,
            SourceCreate(kind="file", title="dup.txt", media_type="text/plain"),
            b"first chunk last chunk",
        )
        assert dup["duplicate"] and dup["source"]["id"] == source_id

    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "0.001")

    async def oversized_source() -> AsyncIterator[bytes]:
        yield b"x" * 1024
        yield b"y" * 1024

    async with db.connection() as lock_conn, transaction(lock_conn):
        await ingestion.lock_notebook(lock_conn)
        async with db.connection() as upload_conn, transaction(upload_conn):
            with pytest.raises(APIError) as exc_info:
                await asyncio.wait_for(
                    service.create(
                        upload_conn,
                        SourceCreate(kind="file", title="big.txt", media_type="text/plain"),
                        oversized_source(),
                    ),
                    2,
                )
            assert (
                exc_info.value.problem.status == 413
                and exc_info.value.problem.code == "upload_too_large"
            )


async def test_cli_source_add_named_pipe_does_not_hold_notebook_lock_while_stalled(
    db: Sandbox, tmp_path: Path
) -> None:
    fifo = tmp_path / "input.md"
    os.mkfifo(fifo)
    env = {**os.environ, "GLM_DATABASES_FILE": str(db.path)}
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("glm")),
        "source",
        "add",
        db.slug,
        str(fifo),
        "--kind",
        "note",
        "--title",
        "Pipe note",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    writer: int | None = None
    try:
        for _ in range(200):
            try:
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                await asyncio.sleep(0.05)
        assert writer is not None, "CLI did not open FIFO for reading"
        os.write(writer, b"partial pipe content\n")
        async with db.connection() as probe, transaction(probe):
            assert await one(probe, "select id from notebook for update nowait") is not None
        os.write(writer, b"final pipe content\n")
        os.close(writer)
        writer = None
        stdout, stderr = await asyncio.wait_for(process.communicate(), 20)
        assert process.returncode == 0, stderr.decode()
    finally:
        if writer is not None:
            os.close(writer)
        if process.returncode is None:
            process.kill()
            await process.wait()

    async with db.connection() as conn:
        listed = await ingestion.listing(conn, ingestion.SourceFilters(), None, 10, None)
        assert len(listed["items"]) == 1
        source_id = listed["items"][0]["id"]
        raw = await ingestion.raw_info(conn, source_id, None)
        assert (
            await blobs.get(conn, raw["raw_sha256"])
            == b"partial pipe content\nfinal pipe content\n"
        )
