"""Notes projections and atomic edit checks. Markdown stays in ingestion BLOBs."""

import hashlib
import json
from typing import Any, BinaryIO

import oracledb

from glm.api.errors import APIError
from glm.db.sql import Connection, execute, one, rows
from glm.dto import new_id
from glm.notes.from_answer import DERIVED_MARKER
from glm.store import ingestion


def revision(source: dict[str, Any]) -> str:
    """Fence both queued content and title-only writes, including job deduplication."""
    return hashlib.sha256(
        json.dumps([source["latest_ingest_job"], source["title"]], ensure_ascii=False).encode()
    ).hexdigest()


async def snapshot(conn: Connection, source_id: str) -> dict[str, Any]:
    # One read-consistent statement pairs text with the fence, even while a worker commits.
    row = await one(
        conn,
        """select s.id,s.title,s.metadata,s.provenance,s.current_version,s.latest_ingest_job,
        s.status,s.updated_at,b.data,v.text_content from sources s
        left join source_ingest_requests r on r.job_id=s.latest_ingest_job
        left join source_versions v on v.source_id=s.id and v.version=s.current_version
        left join blobs b on b.sha256=coalesce(r.raw_sha256,v.raw_sha256)
        where s.id=:id and s.kind='note' and s.deleted_at is null
        and s.publisher_document_id is null""",
        {"id": source_id},
    )
    if row is None:
        raise KeyError(source_id)
    raw = row.pop("data")
    fallback = row.pop("text_content")
    row["text"] = raw.decode("utf-8") if raw is not None else fallback or ""
    row["base_version"] = row.pop("current_version") or 0
    row["revision"] = revision(row)
    row.pop("latest_ingest_job")
    from glm.archive.links import targets

    row["resolved_links"] = await targets(conn, row["text"])
    return row


async def prepare_edit(
    conn: Connection,
    source_id: str,
    text: str,
    base_version: int | None,
    base_revision: str | None,
    revision_supplied: bool,
) -> dict[str, Any] | None:
    source = await ingestion.lock_source(conn, source_id)
    if source["metadata"].get("managed_by"):
        raise APIError(409, "source_managed", "Edit this note in its owning application")
    if base_version is not None:
        conflict = base_version != (source["current_version"] or 0)
        if revision_supplied:
            conflict |= base_revision != revision(source)
        else:
            # Version-only clients cannot overwrite an unpublished request.
            conflict |= source["status"] in {"pending", "processing", "failed"}
        if conflict:
            return {
                "type": "about:blank",
                "status": 409,
                "code": "version_conflict",
                "title": "Version conflict",
                "detail": "This note has changed since it was opened",
                "current_version": source["current_version"] or 0,
                "current_revision": revision(source),
            }
    if (
        DERIVED_MARKER in text
        and source["kind"] == "note"
        and source["publisher_document_id"] is None
    ):
        await execute(
            conn, "update sources set provenance='derived' where id=:id", {"id": source_id}
        )
    return None


async def listing(conn: Connection, q: str, sort: str, offset: int, limit: int) -> dict[str, Any]:
    result = await rows(
        conn,
        """select s.id,s.title,s.provenance,s.metadata,s.current_version,s.status,s.updated_at
        from sources s left join source_versions v
        on v.source_id=s.id and v.version=s.current_version
        where s.kind='note' and s.deleted_at is null
        and s.publisher_document_id is null
        and (:q is null or instr(lower(s.title),lower(:q))>0
             or dbms_lob.instr(lower(v.text_content),lower(:q))>0)
        order by case when json_value(s.metadata,'$.notes_pinned')='true' then 0 else 1 end,
        case when :sorting='title' then lower(s.title) end asc,
        case when :sorting='oldest' then s.created_at end asc,
        s.updated_at desc,s.id desc offset :offset rows fetch next :lim rows only""",
        {"q": q, "sorting": sort, "offset": offset, "lim": limit + 1},
    )
    return {
        "items": result[:limit],
        "next_cursor": str(offset + limit) if len(result) > limit else None,
    }


async def citing(conn: Connection, source_id: str) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select s.id,s.title,v.text_content from sources s join source_versions v
        on v.source_id=s.id and v.version=s.current_version
        where s.kind='note' and s.deleted_at is null
        and s.publisher_document_id is null
        and dbms_lob.instr(v.text_content,:needle)>0
        order by s.updated_at desc fetch first 200 rows only""",
        {"needle": "source=" + source_id},
    )


async def put_attachment(conn: Connection, file: BinaryIO, filename: str, media_type: str) -> str:
    ident = new_id()
    lob = await conn.createlob(oracledb.DB_TYPE_BLOB)
    offset = 1
    try:
        while chunk := file.read(1024 * 1024):
            await lob.write(chunk, offset)
            offset += len(chunk)
        await execute(
            conn,
            "insert into note_attachments(id,filename,media_type,byte_size,data) "
            "values(:id,:filename,:media,:nbytes,:data)",
            {
                "id": ident,
                "filename": filename,
                "media": media_type,
                "nbytes": offset - 1,
                "data": lob,
            },
        )
    finally:
        del lob
    return ident


async def attachment(conn: Connection, ident: str) -> dict[str, Any]:
    row = await one(conn, "select * from note_attachments where id=:id", {"id": ident})
    if row is None:
        raise KeyError(ident)
    return row


async def reference_titles(conn: Connection, ids: list[str]) -> dict[str, str | None]:
    result = await rows(
        conn,
        """select id,title from sources where deleted_at is null
        and id in (select id from json_table(:ids,'$[*]' columns(id varchar2(26) path '$')))""",
        {"ids": json.dumps(ids)},
    )
    return {row["id"]: row["title"] for row in result}


async def creation(conn: Connection, key: str) -> str | None:
    await one(conn, "select id from notebook for update")
    row = await one(
        conn,
        """select id,deleted_at from sources
        where publisher_document_id is null
        and json_value(metadata,'$.notes_create_key' returning varchar2(64))=:key""",
        {"key": key},
    )
    if row and row["deleted_at"] is not None:
        raise APIError(409, "note_deleted", "The note created by this request was deleted")
    return row["id"] if row else None
