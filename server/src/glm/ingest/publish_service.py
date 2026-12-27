"""Publisher transactions reuse ingestion's bytes, queue payload and worker."""

import asyncio
import hashlib
from typing import BinaryIO

import oracledb

from glm.db.sql import Connection
from glm.dto import AccessToken
from glm.ingest.publish_models import Declaration
from glm.store import blobs, publish


async def put(
    conn: Connection,
    token: AccessToken,
    doc_key: str,
    body: Declaration,
    data: bytes | BinaryIO,
    kind: str,
    prepared: tuple[str, int],
    *,
    fence: bool = False,
) -> publish.Outcome:
    raw_sha256, size = prepared
    fingerprint = body.fingerprint(kind, raw_sha256)
    # Temporary LOB writes do not publish durable state. Complete the transfer before
    # the notebook lock, then recheck credentials, CAS and limits before storing it.
    lob = await conn.createlob(oracledb.DB_TYPE_BLOB)
    try:
        if isinstance(data, bytes):
            await lob.write(data)
        else:
            offset = 1
            while part := await asyncio.to_thread(data.read, 1024 * 1024):
                await lob.write(part, offset)
                offset += len(part)
        current = await publish.lock(conn, token, doc_key)
        result = await publish.decide(
            conn, current, body.expected_version, fingerprint, body.stored(kind), fence=fence
        )
        if result is not None:
            return result
        limited = await publish.admission(conn, current, size)
        if limited is not None:
            return limited
        raw = await blobs.put_prepared(
            conn, lob, raw_sha256, size, body.media_type, submitted_info=True
        )
        return await publish.accept(conn, current, body.stored(kind), fingerprint, raw.sha256)
    finally:
        # The driver releases temporary LOBs when discarded; insertion can invalidate
        # their locator, so do not issue isopen/close calls here.
        del lob


def prepare(data: bytes | BinaryIO) -> tuple[str, int]:
    """Hash the complete disk spool before opening a mutation transaction."""
    if isinstance(data, bytes):
        return hashlib.sha256(data).hexdigest(), len(data)
    digest, size = hashlib.sha256(), 0
    while part := data.read(1024 * 1024):
        digest.update(part)
        size += len(part)
    data.seek(0)
    return digest.hexdigest(), size
