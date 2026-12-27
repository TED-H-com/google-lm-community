"""Content-addressed BLOBs; stream ingestion uses a request-local disk spool."""

import hashlib
import tempfile
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import oracledb

from glm.config import Settings
from glm.db.sql import Connection, error_code, execute, one
from glm.dto import BlobInfo
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings


@dataclass(frozen=True)
class StagedBlob:
    spool: BinaryIO
    sha256: str
    byte_size: int


async def exists(conn: Connection, sha256: str) -> bool:
    return (
        await one(conn, "select sha256 from blobs where sha256=:sha", {"sha": sha256}) is not None
    )


async def size(conn: Connection, sha256: str) -> int | None:
    row = await one(conn, "select byte_size from blobs where sha256=:sha", {"sha": sha256})
    return row["byte_size"] if row else None


@asynccontextmanager
async def stage(
    data: bytes | AsyncIterable[bytes],
    *,
    spool_dir: Path | None = None,
) -> AsyncIterator[StagedBlob]:
    """Spool and hash bytes or an async byte stream before taking any database lock."""
    directory = (spool_dir or Settings().spool_dir).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    # Default is a private user cache, never /tmp. Operators must use a disk-backed path.
    with tempfile.TemporaryFile(dir=directory) as spool:
        digest, length = hashlib.sha256(), 0
        if isinstance(data, bytes):
            spool.write(data)
            digest.update(data)
            length = len(data)
        else:
            async for part in data:
                spool.write(part)
                digest.update(part)
                length += len(part)
        yield StagedBlob(spool=spool, sha256=digest.hexdigest(), byte_size=length)


async def put_staged(
    conn: Connection,
    staged: StagedBlob,
    media_type: str | None = None,
    *,
    submitted_info: bool = False,
) -> BlobInfo:
    """Deduplicate a staged temporary file without committing the caller's transaction."""
    sha = staged.sha256
    length = staged.byte_size
    if not await exists(conn, sha):
        lob = await conn.createlob(oracledb.DB_TYPE_BLOB)
        try:
            staged.spool.seek(0)
            offset = 1
            while part := staged.spool.read(1024 * 1024):
                await lob.write(part, offset)
                offset += len(part)
            try:
                # Oracle copies the entire temporary LOB in this one call. At the upload
                # limit it is bulk work, not a 15-second metadata query.
                with call_limit(conn, OpsSettings().blob_call_seconds):
                    await execute(
                        conn,
                        """insert into blobs(sha256,byte_size,media_type,data)
                        values(:sha,:n,:m,:data)""",
                        {"sha": sha, "n": length, "m": media_type, "data": lob},
                    )
            except Exception as exc:
                if error_code(exc) != 1:
                    raise
        finally:
            # The driver releases temporary LOB locators when their object is discarded.
            # Insertion may already invalidate the locator; do not call isopen/close on it.
            del lob
    if submitted_info:
        return BlobInfo(sha256=sha, byte_size=length, media_type=media_type)
    row = await one(
        conn, "select sha256,byte_size,media_type from blobs where sha256=:sha", {"sha": sha}
    )
    assert row is not None
    return BlobInfo.model_validate(row)


async def put(
    conn: Connection,
    data: bytes | AsyncIterable[bytes],
    media_type: str | None = None,
    *,
    spool_dir: Path | None = None,
    submitted_info: bool = False,
) -> BlobInfo:
    """Deduplicate bytes, or an async byte stream, without committing the caller's transaction."""
    async with stage(data, spool_dir=spool_dir) as staged:
        return await put_staged(conn, staged, media_type, submitted_info=submitted_info)


async def get(conn: Connection, sha256: str) -> bytes | None:
    row = await one(conn, "select data from blobs where sha256=:sha", {"sha": sha256})
    return (row["data"] or b"") if row else None


async def stream(
    conn: Connection,
    sha256: str,
    chunk_size: int = 1024 * 1024,
    *,
    start: int = 0,
    end: int | None = None,
) -> AsyncGenerator[bytes, None]:
    """Connection must stay acquired until the iterator is exhausted or closed."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    with conn.cursor() as cursor:
        await cursor.execute(
            "select data as blob_stream from blobs where sha256=:sha",
            {"sha": sha256},
            fetch_lobs=True,
        )
        row = await cursor.fetchone()
        if row is None:
            raise KeyError(sha256)
        lob = row[0]
        offset = start + 1
        stop = await lob.size() if end is None else end
        while offset <= stop:
            part = await lob.read(offset, min(chunk_size, stop - offset + 1))
            if not part:
                break
            yield part
            offset += len(part)


async def put_prepared(
    conn: Connection,
    data: oracledb.AsyncLOB,
    sha256: str,
    byte_size: int,
    media_type: str | None = None,
    *,
    submitted_info: bool = False,
) -> BlobInfo:
    """Publish an internally prepared, SHA-256-verified temporary BLOB.

    The caller hashes and streams bytes into the temporary LOB before taking its
    publication lock. This avoids taking a blob row lock before a gateway clock
    lock, and avoids holding that clock lock throughout a large LOB upload.
    """
    if not await exists(conn, sha256):
        try:
            with call_limit(conn, OpsSettings().blob_call_seconds):
                await execute(
                    conn,
                    "insert into blobs(sha256,byte_size,media_type,data) values(:sha,:n,:m,:data)",
                    {"sha": sha256, "n": byte_size, "m": media_type, "data": data},
                )
        except Exception as exc:
            if error_code(exc) != 1:
                raise
    if submitted_info:
        return BlobInfo(sha256=sha256, byte_size=byte_size, media_type=media_type)
    row = await one(
        conn, "select sha256,byte_size,media_type from blobs where sha256=:sha", {"sha": sha256}
    )
    assert row is not None
    return BlobInfo.model_validate(row)


async def release(conn: Connection, hashes: Iterable[str | None]) -> int:
    """Release candidate blob hashes if no foreign-key child in any table refers to them."""
    released = 0
    for sha in sorted({h for h in hashes if h}):
        await execute(conn, "savepoint glm_blob_release")
        try:
            released += await execute(conn, "delete from blobs where sha256=:sha", {"sha": sha})
        except Exception as exc:
            await execute(conn, "rollback to savepoint glm_blob_release")
            if error_code(exc) != 2292:
                raise
    return released
