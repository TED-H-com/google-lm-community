"""Approved publisher notes for the read-only project preview."""

import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import date

import oracledb

from glm.db.sql import Connection, one

_MATCHES = """
from sources s
join publish_documents d on d.id=s.publisher_document_id and d.source_id=s.id
join source_versions v on v.source_id=s.id and v.version=s.current_version
where s.deleted_at is null and s.enabled=1 and s.status='ready'
  and s.provenance='derived' and s.approved_version=v.version
  and json_value(s.metadata, '$.producer_metadata.project.stringOnly()')=:project
"""


@dataclass(frozen=True)
class Note:
    source_id: str
    version: int
    doc_key: str
    title: str
    summary: str
    digest: str
    updated: date


async def _summary(lob: oracledb.AsyncLOB | None) -> str:
    """Collapse whitespace before cutting. Oracle CLOB offsets count UTF-16 units."""
    text = ""
    offset = 1
    while lob is not None:
        amount = 2048
        try:
            part = await lob.read(offset, amount)
        except UnicodeDecodeError:  # The last unit was half of a surrogate pair.
            amount -= 1
            part = await lob.read(offset, amount)
        if not part:
            break
        assert isinstance(part, str)
        text = re.sub(r"\s+", " ", text + part).lstrip()
        if len(text.rstrip()) > 280:
            return text[:279] + "…"
        units = len(part.encode("utf-16-le")) // 2
        if units < amount:
            break
        offset += units
    return text.rstrip()


async def notes(conn: Connection, project: str) -> AsyncGenerator[tuple[int, Note]]:
    """Count and stream from one snapshot, leaving unread CLOBs in Oracle."""
    with conn.cursor() as cursor:
        cursor.arraysize = 16
        await cursor.execute(
            """select count(*) over (), s.id, v.version, d.doc_key, s.title,
                      v.text_content, v.content_sha256, sys_extract_utc(s.updated_at)"""
            + _MATCHES
            + " order by s.updated_at desc, s.id",
            {"project": project},
            fetch_lobs=True,
        )
        async for total, sid, version, key, title, lob, digest, updated in cursor:
            yield (
                total,
                Note(sid, version, key, title or key, await _summary(lob), digest, updated.date()),
            )


async def count(conn: Connection, project: str) -> int:
    """After truncation, later notebooks contribute only to the omitted count."""
    row = await one(conn, "select count(*) n " + _MATCHES, {"project": project})
    assert row is not None
    return row["n"]
