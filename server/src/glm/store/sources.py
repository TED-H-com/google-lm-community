"""Sources and atomic version ingestion; text must already be normalized by the extractor."""

import hashlib
from collections.abc import Sequence
from typing import Literal

import oracledb

from glm.db.sql import Connection, execute, executemany, one, pagination, rows
from glm.dto import (
    ChunkInput,
    JsonObject,
    Page,
    Source,
    SourceCreate,
    SourceFilters,
    SourcePatch,
    SourceStatus,
    Vector,
    VersionResult,
    new_id,
)
from glm.store import publish_control, vectors

PUBLISHER = """(select json_object('producer' value p.name,'doc_key' value d.doc_key,
    'control' value case when d.hold_reason is null then 'producer' else 'owner' end returning json)
    from publish_documents d join publish_producers p on p.id=d.producer_id
    where d.id=s.publisher_document_id) publisher"""


async def create(conn: Connection, value: SourceCreate) -> Source:
    fields = value.model_dump()
    if value.title and value.title.strip():
        fields["metadata"] = {**value.metadata, "title_origin": "given"}
    fields["enabled"] = int(value.enabled)
    fields["id"] = new_id()
    columns = ",".join(fields)
    await execute(
        conn, f"insert into sources({columns}) values({','.join(':' + k for k in fields)})", fields
    )
    result = await get(conn, fields["id"])
    assert result is not None
    return result


async def get(conn: Connection, source_id: str, *, include_deleted: bool = False) -> Source | None:
    sql = f"select s.*, {PUBLISHER} from sources s where s.id=:id"
    if not include_deleted:
        sql += " and deleted_at is null"
    row = await one(conn, sql, {"id": source_id})
    return Source.model_validate(row) if row else None


async def list_sources(
    conn: Connection,
    filters: SourceFilters | None = None,
    *,
    limit: int = 50,
    cursor: str | None = None,
) -> Page[Source]:
    binds = pagination(limit, cursor)
    sql = (
        f"select s.*, {PUBLISHER} from sources s where deleted_at is null "
        "and (:page_cursor is null or id>:page_cursor)"
    )
    for key, value in (filters or SourceFilters()).model_dump(exclude_none=True).items():
        sql += f" and {key}=:{key}"
        binds[key] = int(value) if isinstance(value, bool) else value
    result = await rows(conn, sql + " order by id fetch first :page_limit rows only", binds)
    items = [Source.model_validate(r) for r in result[:limit]]
    return Page(items=items, next_cursor=items[-1].id if len(result) > limit else None)


async def update(
    conn: Connection, source_id: str, patch: SourcePatch, *, preserve_title_origin: bool = False
) -> Source:
    fields = patch.model_dump(exclude_unset=True)
    if "metadata" in fields and fields["metadata"] is None:
        raise ValueError("metadata cannot be null")
    if patch.title and patch.title.strip() and not preserve_title_origin:
        metadata = patch.metadata
        if metadata is None:
            current = await get(conn, source_id)
            if current is None:
                raise KeyError(source_id)
            metadata = current.metadata
        fields["metadata"] = {**metadata, "title_origin": "given"}
    for key in ("enabled", "metadata"):
        if key in fields and fields[key] is None:
            raise ValueError(f"{key} cannot be null")
    if "enabled" in fields:
        fields["enabled"] = int(fields["enabled"])
    if fields:
        await execute(
            conn,
            "update sources set "
            + ",".join(f"{k}=:{k}" for k in fields)
            + ",updated_at=systimestamp where id=:id and deleted_at is null",
            {**fields, "id": source_id},
        )
    result = await get(conn, source_id)
    if result is None:
        raise KeyError(source_id)
    return result


async def set_status(
    conn: Connection, source_id: str, status: SourceStatus, detail: str | None = None
) -> None:
    changed = await execute(
        conn,
        """update sources set status=:s,status_detail=:d,
        updated_at=systimestamp where id=:id and deleted_at is null""",
        {"s": status, "d": detail, "id": source_id},
    )
    if not changed:
        raise KeyError(source_id)


async def soft_delete(
    conn: Connection,
    source_id: str,
    *,
    publisher: bool = False,
    actor: str = "system:source",
) -> None:
    if not publisher:
        await publish_control.hold_source(conn, source_id, "owner_deleted", actor)
    await execute(
        conn, "update sources set deleted_at=systimestamp,enabled=0 where id=:id", {"id": source_id}
    )


async def hard_delete(
    conn: Connection,
    source_id: str,
    *,
    publisher: bool = False,
    actor: str = "system:source",
) -> None:
    """Cascade versions, chunks and vectors; shared content-addressed raw blobs remain."""
    if not publisher:
        await publish_control.hold_source(conn, source_id, "owner_deleted", actor)
    await execute(conn, "delete from sources where id=:id", {"id": source_id})


async def add_version(
    conn: Connection,
    source_id: str,
    text: str,
    chunk_list: Sequence[ChunkInput],
    *,
    structure: JsonObject | None = None,
    raw_sha256: str | None = None,
    extractor: str | None = None,
    token_estimate: int | None = None,
    embeddings: Sequence[Vector] | None = None,
    embedding_set_id: str | None = None,
    replace_chunks: bool = False,
) -> VersionResult:
    """Atomically append a version and switch current chunks, without committing.

    Supply embedding_set_id when vectors were computed before acquiring this connection;
    a concurrent model switch then fails safely instead of writing vectors to the wrong set.
    Same content only updates last_checked_at unless replace_chunks requests an atomic
    rebuild within that version. A failed append/rebuild rolls back to a savepoint.
    Citation ranges must reproduce each chunk exactly from the supplied Unicode text.
    """
    await execute(conn, "savepoint glm_add_version")
    try:
        await one(conn, "select id from notebook for update")
        source = await one(
            conn,
            "select * from sources where id=:id and deleted_at is null for update",
            {"id": source_id},
        )
        if source is None:
            raise KeyError(source_id)
        digest = hashlib.sha256(text.encode()).hexdigest()
        # Merge into serialized text to force a full native JSON image the thin driver can read.
        checked = {"last_checked_sha256": raw_sha256}
        current = source["current_version"]
        unchanged = False
        if current:
            previous = await one(
                conn,
                """select content_sha256 from source_versions
                where source_id=:id and version=:v""",
                {"id": source_id, "v": current},
            )
            unchanged = bool(previous and previous["content_sha256"] == digest)
            if unchanged and not replace_chunks:
                await execute(
                    conn,
                    """update sources set last_checked_at=systimestamp,status='ready',
                    status_detail=null,
                    metadata=case when :raw_hash is null then metadata
                      else json_mergepatch(json_serialize(metadata returning clob),
                        :patch returning json) end,
                    updated_at=systimestamp where id=:id""",
                    {"id": source_id, "raw_hash": raw_sha256, "patch": checked},
                )
                return VersionResult(source_id=source_id, version=current, changed=False)
        for chunk in chunk_list:
            if not 0 <= chunk.char_start <= chunk.char_end <= len(text):
                raise ValueError("Chunk range outside source text")
            if (
                text[chunk.char_start : chunk.char_end] != chunk.text_content
                or not chunk.text_content
            ):
                raise ValueError("Chunk text must equal its nonempty source character range")
        if replace_chunks and (not chunk_list or embeddings is None):
            raise ValueError("Reprocessing requires passages and their embeddings")
        version = current if unchanged else (current or 0) + 1
        if unchanged:
            # Vector tables cascade on chunk deletion; readers see the old set until commit.
            await execute(
                conn,
                "delete from chunks where source_id=:id and version=:v",
                {"id": source_id, "v": version},
            )
        await execute(
            conn,
            """update source_versions set raw_sha256=:raw_hash,
            raw_content_sha256=:raw_hash,extractor=:e,structure=:s,
            char_count=:n,token_estimate=:tokens,text_content=:text,content_sha256=:sha
            where source_id=:id and version=:v"""
            if unchanged
            else """insert into source_versions
            (source_id,version,content_sha256,raw_sha256,raw_content_sha256,extractor,text_content,structure,char_count,token_estimate)
            values(:id,:v,:sha,:raw_hash,:raw_hash,:e,:text,:s,:n,:tokens)""",
            {
                "id": source_id,
                "v": version,
                "sha": digest,
                "raw_hash": raw_sha256,
                "e": extractor,
                "text": text,
                "s": structure,
                "n": len(text),
                "tokens": token_estimate,
            },
        )
        chunk_ids = [new_id() for _ in chunk_list]
        chunk_rows = [
            {
                **chunk.model_dump(),
                "id": chunk_id,
                "source_id": source_id,
                "version": version,
                "ordinal": ordinal,
            }
            for ordinal, (chunk_id, chunk) in enumerate(zip(chunk_ids, chunk_list, strict=True))
        ]
        if chunk_rows:
            fields = chunk_rows[0]
            await executemany(
                conn,
                "insert into chunks("
                + ",".join(fields)
                + ") values("
                + ",".join(":" + key for key in fields)
                + ")",
                chunk_rows,
                {
                    "anchor": oracledb.DB_TYPE_JSON,
                    "page_from": oracledb.DB_TYPE_NUMBER,
                    "page_to": oracledb.DB_TYPE_NUMBER,
                    "token_estimate": oracledb.DB_TYPE_NUMBER,
                },
            )
        if embeddings is not None:
            active = await vectors.active(conn)
            if embedding_set_id is not None and embedding_set_id != active.id:
                raise ValueError("Active embedding set changed; recompute embeddings")
            await vectors.write(conn, active.id, chunk_ids, embeddings)
        await execute(
            conn,
            "delete from chunks where source_id=:id and version<>:v",
            {"id": source_id, "v": version},
        )
        await execute(
            conn,
            """update sources set current_version=:v,status='ready',status_detail=null,
            last_checked_at=systimestamp,
            last_changed_at=case when :changed=1 then systimestamp else last_changed_at end,
            metadata=case when :has_current=0 or :raw_hash is null or :replace_chunks=1
              then metadata
              else json_mergepatch(json_serialize(metadata returning clob),
                :patch returning json) end,
            updated_at=systimestamp
            where id=:id""",
            {
                "id": source_id,
                "v": version,
                "changed": int(not unchanged),
                "has_current": int(bool(current)),
                "raw_hash": raw_sha256,
                "patch": checked,
                "replace_chunks": int(replace_chunks),
            },
        )
        return VersionResult(
            source_id=source_id, version=version, changed=not unchanged, chunk_ids=chunk_ids
        )
    except BaseException:
        await execute(conn, "rollback to savepoint glm_add_version")
        raise


async def set_approval(
    conn: Connection,
    source_id: str,
    version: int,
    actor: str,
    via: Literal["owner", "producer"],
) -> None:
    await execute(
        conn,
        """update sources set approved_version=:v,approved_at=systimestamp,
        approved_by=:actor,approved_via=:via,updated_at=systimestamp
        where id=:id and deleted_at is null""",
        {"v": version, "actor": actor, "via": via, "id": source_id},
    )


async def clear_approval(conn: Connection, source_id: str) -> None:
    await execute(
        conn,
        """update sources set approved_version=null,approved_at=null,
        approved_by=null,approved_via=null,updated_at=systimestamp
        where id=:id and deleted_at is null""",
        {"id": source_id},
    )
