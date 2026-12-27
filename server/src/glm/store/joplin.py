"""Oracle persistence for the Joplin gateway. Callers commit; all writers share lock()."""

import hashlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any, BinaryIO

import oracledb

from glm.db.sql import Connection, execute, one, rows
from glm.dto import Job
from glm.joplin.format import Item, item_path, parse
from glm.joplin.settings import JoplinSettings
from glm.store import audit, blobs, ingestion, jobs, publish_control

ROOT = "/"


class TargetUnavailable(RuntimeError):
    pass


async def state(conn: Connection, *, lock: bool = False) -> dict[str, Any]:
    if lock:
        # Projection can share blobs with a publisher: notebook precedes clock/blob/source.
        await one(conn, "select id from notebook for update")
    value = await one(conn, "select * from joplin_state" + (" for update" if lock else ""))
    assert value is not None
    return value


def check_target(value: dict[str, Any], generation: str | None) -> None:
    if not value["enabled"] or value["generation"] != generation:
        raise TargetUnavailable(
            "Joplin target is disabled or retired; reconnect using new settings"
        )


async def enqueue_projection(conn: Connection) -> None:
    await jobs.enqueue(conn, "joplin.project", dedupe_key="joplin.project")


async def catalog_put(
    conn: Connection,
    item: Item,
    sha: str,
    actor: str,
    *,
    origin: str = "sync",
    resource_sha: str | None = None,
) -> None:
    await execute(
        conn,
        """merge into joplin_catalog c using (select :id item_id from dual) s
        on (c.item_id=s.item_id)
        when matched then update set item_type=:kind,item_data=:data,item_sha=:sha,
          resource_sha=coalesce(:resource_sha,c.resource_sha),deleted=0,dirty=1,
          origin=:origin,actor=:actor,skip_reason=null,updated_at=systimestamp
        when not matched then insert(item_id,item_type,item_data,item_sha,resource_sha,origin,actor)
        values(:id,:kind,:data,:sha,:resource_sha,:origin,:actor)""",
        {
            "id": item.id,
            "kind": item.type,
            "data": item.dump(),
            "sha": sha,
            "resource_sha": resource_sha,
            "origin": origin,
            "actor": actor,
        },
    )
    # These graph items can arrive after notes. Recompute metadata in bounded worker batches.
    if item.type in {2, 5, 6, 4}:
        await execute(conn, "update joplin_catalog set dirty=1 where item_type=1")


async def put(
    conn: Connection,
    path: str,
    spool: BinaryIO,
    actor: str,
    *,
    generation: str | None = None,
    internal: bool = False,
    expected_sha: str | None = None,
) -> dict[str, Any]:
    """Stage bytes, then serialize publication through commit. No network upload under lock."""
    spool.seek(0)
    digest, length = hashlib.sha256(), 0
    while part := spool.read(1024 * 1024):
        digest.update(part)
        length += len(part)
    sha = digest.hexdigest()
    parsed: Item | None = None
    info: dict[str, Any] | None = None
    if item_path(path):
        spool.seek(0)
        parsed = parse(spool.read(), path)
    elif path == "info.json":
        spool.seek(0)
        try:
            info = json.loads(spool.read())
            if (
                not isinstance(info, dict)
                or not isinstance(info.get("version"), int)
                or info["version"] <= 0
            ):
                raise ValueError()
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("info.json requires valid JSON with a positive version") from exc
    blob_sha = None
    spool.seek(0)
    lob = await conn.createlob(oracledb.DB_TYPE_BLOB)
    offset = 1
    while part := spool.read(1024 * 1024):
        await lob.write(part, offset)
        offset += len(part)
    clock = await state(conn, lock=True)
    if not internal:
        check_target(clock, generation)
    old = await one(
        conn, "select sha256,deleted,mtime_s,seq from joplin_files where path=:p", {"p": path}
    )
    if expected_sha is not None and (not old or old["deleted"] or old["sha256"] != expected_sha):
        raise TargetUnavailable("Client changed this note; write-back relinquished ownership")
    if old and not old["deleted"] and old["sha256"] == sha:
        return {**old, "changed": False, "created": False}
    mtime = max(int(time.time()), clock["last_mtime"], (old["mtime_s"] + 1) if old else 0)
    # Bound equal-timestamp groups during bulk server publication without slowing normal sync.
    if clock["last_seq"] and clock["last_seq"] % 50 == 0:
        mtime = max(mtime, clock["last_mtime"] + 1)
    if mtime > time.time() + JoplinSettings().joplin_clock_lead_seconds:
        raise TargetUnavailable("Joplin logical clock is ahead; retry this write shortly")
    if path.startswith(".resource/"):
        blob = await blobs.put_prepared(conn, lob, sha, length)
        blob_sha = blob.sha256
        lob = None
    seq = clock["last_seq"] + 1
    if old and not old["deleted"]:
        await execute(
            conn,
            """insert into joplin_history
            (path,seq,data,blob_sha256,sha256,mtime_s,written_by,written_at)
            select path,seq,data,blob_sha256,sha256,mtime_s,written_by,written_at
            from joplin_files where path=:p""",
            {"p": path},
        )
    await execute(
        conn,
        """merge into joplin_files f using (select :p path from dual) s
        on (f.path=s.path) when matched then update set data=:data,blob_sha256=:blob_sha,
        sha256=:sha,byte_size=:n,mtime_s=:mtime,seq=:seq,deleted=0,item_type=:kind,
        item_id=:item_id,written_by=:actor,written_at=systimestamp
        when not matched then insert(path,parent_path,data,blob_sha256,sha256,byte_size,
        mtime_s,seq,item_type,item_id,written_by)
        values(:p,:parent,:data,:blob_sha,:sha,:n,:mtime,:seq,:kind,:item_id,:actor)""",
        {
            "p": path,
            "parent": path.rpartition("/")[0] or ROOT,
            "data": lob,
            "blob_sha": blob_sha,
            "sha": sha,
            "n": length,
            "mtime": mtime,
            "seq": seq,
            "kind": parsed.type if parsed else None,
            "item_id": parsed.id if parsed else None,
            "actor": actor,
        },
    )
    await execute(conn, "update joplin_state set last_mtime=:m,last_seq=:s", {"m": mtime, "s": seq})
    if parsed:
        resource = (
            await one(
                conn,
                "select blob_sha256 from joplin_files where path=:p and deleted=0",
                {"p": f".resource/{parsed.id}"},
            )
            if parsed.type == 4
            else None
        )
        await catalog_put(
            conn, parsed, sha, actor, resource_sha=resource["blob_sha256"] if resource else None
        )
        await enqueue_projection(conn)
    elif blob_sha:
        await execute(
            conn,
            "update joplin_catalog set resource_sha=:sha,dirty=1 where item_id=:id and item_type=4",
            {"sha": blob_sha, "id": path.split("/")[1]},
        )
        await enqueue_projection(conn)
    if info is not None:
        await audit.append(conn, actor, "joplin.info.write", detail={"seq": seq})
        await execute(conn, "update joplin_catalog set dirty=1 where item_type in (1,4)")
        await enqueue_projection(conn)
    return {
        "sha256": sha,
        "mtime_s": mtime,
        "seq": seq,
        "changed": True,
        "created": not old or bool(old["deleted"]),
    }


async def delete(conn: Connection, path: str, actor: str, generation: str | None) -> bool:
    clock = await state(conn, lock=True)
    check_target(clock, generation)
    old = await one(
        conn, "select item_id,item_type from joplin_files where path=:p and deleted=0", {"p": path}
    )
    if not old:
        return False
    await execute(
        conn,
        """insert into joplin_history
        (path,seq,data,blob_sha256,sha256,mtime_s,written_by,written_at)
        select path,seq,data,blob_sha256,sha256,mtime_s,written_by,written_at
        from joplin_files where path=:p""",
        {"p": path},
    )
    await execute(
        conn,
        "update joplin_files set deleted=1,data=null,blob_sha256=null,seq=:s where path=:p",
        {"p": path, "s": clock["last_seq"] + 1},
    )
    await execute(conn, "update joplin_state set last_seq=last_seq+1")
    if old["item_id"]:
        await execute(
            conn,
            "update joplin_catalog set deleted=1,dirty=1 where item_id=:id",
            {"id": old["item_id"]},
        )
        if old["item_type"] in {2, 4, 5, 6}:
            await execute(conn, "update joplin_catalog set dirty=1 where item_type=1")
    elif path.startswith(".resource/"):
        await execute(
            conn,
            "update joplin_catalog set resource_sha=null,dirty=1 where item_id=:id",
            {"id": path.split("/")[1]},
        )
    await enqueue_projection(conn)
    await audit.append(conn, actor, "joplin.delete", target_id=old["item_id"])
    return True


async def listing(
    conn: Connection, parent: str, generation: str | None
) -> AsyncIterator[dict[str, Any]]:
    """One indexed statement, one Oracle read-consistent snapshot, bounded fetch buffers."""
    with conn.cursor() as cursor:
        cursor.arraysize = 256
        await cursor.execute(
            """select s.enabled,s.generation,f.path,f.mtime_s,f.byte_size,
            case when f.item_type=4 and not exists
            (select 1 from joplin_files r where r.path='.resource/'||f.item_id
             and r.deleted=0 and r.blob_sha256 is not null) then 1 else 0 end missing_blob
            from joplin_state s left join joplin_files f
            on f.parent_path=:parent and f.deleted=0 where s.singleton=1 order by f.path""",
            {"parent": parent or ROOT},
        )
        async for row in cursor:
            check_target({"enabled": row[0], "generation": row[1]}, generation)
            if row[5]:
                raise TargetUnavailable("Resource metadata is waiting for its attachment bytes")
            if row[2] is not None:
                yield {"path": row[2], "mtime_s": row[3], "byte_size": row[4]}


async def stat(conn: Connection, path: str, generation: str | None) -> dict[str, Any] | None:
    result = await one(
        conn,
        """select s.enabled,s.generation,f.path,f.mtime_s,f.byte_size,
        f.sha256,f.blob_sha256 from joplin_state s left join joplin_files f
        on f.path=:p and f.deleted=0 where s.singleton=1""",
        {"p": path},
    )
    assert result is not None
    check_target(result, generation)
    return result if result["path"] else None


async def download(
    conn: Connection, path: str, spool: BinaryIO, generation: str | None
) -> dict[str, Any] | None:
    # The payload and its headers come from the same statement, including concurrent replacement.
    with conn.cursor() as cursor:
        await cursor.execute(
            """select s.enabled,s.generation,f.path,f.mtime_s,f.byte_size,f.sha256,
            coalesce(f.data,b.data) as dav_stream
            from joplin_state s left join joplin_files f on f.path=:p and f.deleted=0
            left join blobs b on b.sha256=f.blob_sha256 where s.singleton=1""",
            {"p": path},
            fetch_lobs=True,
        )
        row = await cursor.fetchone()
        assert row is not None
        check_target({"enabled": row[0], "generation": row[1]}, generation)
        if row[2] is None:
            return None
        if row[6] is None:
            raise TargetUnavailable("Attachment bytes are temporarily unavailable")
        offset = 1
        while chunk := await row[6].read(offset, 1024 * 1024):
            spool.write(chunk)
            offset += len(chunk)
        if spool.tell() != row[4]:
            raise TargetUnavailable("Incomplete attachment read; retry")
        spool.seek(0)
        return {"path": row[2], "mtime_s": row[3], "byte_size": row[4], "sha256": row[5]}


async def get_bytes(conn: Connection, path: str) -> bytes | None:
    row = await one(conn, "select data from joplin_files where path=:p and deleted=0", {"p": path})
    return row["data"] if row else None


async def encrypted_target(conn: Connection) -> bool:
    data = await get_bytes(conn, "info.json")
    info = json.loads(data) if data else {}
    e2ee = info.get("e2ee", {})
    return bool(e2ee.get("value")) if isinstance(e2ee, dict) else False


async def activity(conn: Connection, agent: str) -> None:
    await execute(
        conn, "update joplin_state set last_activity=systimestamp,user_agent=:a", {"a": agent[:250]}
    )


async def catalog(conn: Connection, *, graph_only: bool = False) -> list[dict[str, Any]]:
    return await rows(
        conn,
        "select * from joplin_catalog" + (" where item_type in (2,4,5,6)" if graph_only else ""),
    )


async def pending(conn: Connection, limit: int = 50) -> list[str]:
    return [
        r["item_id"]
        for r in await rows(
            conn,
            "select item_id from joplin_catalog where dirty=1 order by item_id "
            "fetch first :n rows only",
            {"n": limit},
        )
    ]


async def link(conn: Connection, ident: str) -> dict[str, Any] | None:
    return await one(conn, "select * from joplin_links where item_id=:id", {"id": ident})


async def save_link(conn: Connection, ident: str, **values: Any) -> None:
    if values.get("source_id") and await publish_control.linked(conn, values["source_id"]):
        raise ValueError("Publisher sources cannot be projected into Joplin")
    allowed = {
        "source_id",
        "provenance",
        "ingest_sha",
        "content_key",
        "server_sha",
        "published_version",
        "published_deleted",
        "client_owned",
    }
    if not values.keys() <= allowed:
        raise ValueError("Unknown link field")
    await execute(
        conn,
        """merge into joplin_links l using (select :id item_id from dual) s
        on (l.item_id=s.item_id) when not matched then insert(item_id) values(:id)""",
        {"id": ident},
    )
    if values:
        await execute(
            conn,
            "update joplin_links set "
            + ",".join(f"{k}=:{k}" for k in values)
            + " where item_id=:id",
            {**values, "id": ident},
        )


async def restore(conn: Connection, source_id: str) -> None:
    await execute(
        conn,
        "update sources set deleted_at=null where id=:id and publisher_document_id is null",
        {"id": source_id},
    )


async def cancel_ingestions(conn: Connection, source_id: str) -> None:
    await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null
        where id in (select job_id from source_ingest_requests where source_id=:id)
        and state in ('queued','running')""",
        {"id": source_id},
    )


async def withdraw(conn: Connection, source_id: str) -> None:
    """Hide a reversible projection without changing the user's inclusion choice."""
    await execute(
        conn,
        "update sources set deleted_at=systimestamp where id=:id and publisher_document_id is null",
        {"id": source_id},
    )


async def clear_ocr_extraction(conn: Connection, source_id: str) -> None:
    """Withdraw only this producer's OCR claim, including on already deleted sources."""
    await execute(
        conn,
        """update sources set metadata=json_mergepatch(
        json_serialize(metadata returning clob), :patch returning json),updated_at=systimestamp
        where id=:id and publisher_document_id is null
        and json_value(metadata,'$.extraction.by')='joplin'""",
        {"id": source_id, "patch": {"extraction": None, "joplin_ocr_resource_id": None}},
    )


async def mark_projected(conn: Connection, ident: str, reason: str | None) -> None:
    await execute(
        conn,
        "update joplin_catalog set dirty=0,skip_reason=:r where item_id=:id",
        {"id": ident, "r": reason},
    )


async def purge(conn: Connection, ident: str, source_id: str | None) -> None:
    """Remove plaintext projections/history, cascade vectors and cancel stale ingestion.

    Unshared raw input blobs are removed too. An independently referenced blob belongs
    to that other source and is retained. Audit entries contain IDs, never plaintext.
    """
    from glm.store import sources

    await ingestion.lock_notebook(conn)
    if source_id and await publish_control.linked(conn, source_id):
        return
    hashes: set[str] = set()
    if source_id:
        for row in await rows(
            conn,
            "select raw_sha256 from source_versions where source_id=:id union "
            "select ingest_sha from joplin_links where source_id=:id union "
            "select json_value(j.payload,'$.raw_sha256') from jobs j "
            "where j.kind='source.ingest' and json_value(j.payload,'$.source_id')=:id",
            {"id": source_id},
        ):
            if row["raw_sha256"]:
                hashes.add(row["raw_sha256"])
        await execute(
            conn,
            """update jobs j set state='cancelled',finished_at=systimestamp,
            result=null,progress=json('{}'),last_error=null
            where j.kind='source.ingest' and json_value(j.payload,'$.source_id')=:id
            and j.state in ('queued','running')""",
            {"id": source_id},
        )
        await sources.hard_delete(conn, source_id)
    for row in await rows(
        conn, "select blob_sha256 from joplin_history where path=:p", {"p": f".resource/{ident}"}
    ):
        if row["blob_sha256"]:
            hashes.add(row["blob_sha256"])
    await execute(
        conn,
        "delete from joplin_history where path in (:p,:respath)",
        {"p": f"{ident}.md", "respath": f".resource/{ident}"},
    )
    await save_link(conn, ident, ingest_sha=None, content_key=None, client_owned=1)
    # Catalog contains only the current encrypted/locked item, never old plaintext.
    await blobs.release(conn, hashes)
    await audit.append(conn, "joplin:projection", "joplin.plaintext.purged", target_id=ident)


async def publish_candidates(conn: Connection, limit: int = 50) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select s.id from sources s left join joplin_links l on l.source_id=s.id
        where s.kind='note' and s.current_version is not null
        and s.publisher_document_id is null
        and (s.created_by is null or s.created_by not like 'joplin:%')
        and coalesce(json_value(s.metadata,'$.managed_by'),'none')<>'joplin'
        and (l.item_id is null or (l.server_sha is not null and l.client_owned=0 and
        (l.published_version<>s.current_version or l.published_deleted<>
        case when s.deleted_at is null then 0 else 1 end)))
        order by s.id fetch first :n rows only""",
        {"n": limit},
    )


async def source_text(conn: Connection, source_id: str) -> str:
    row = await one(
        conn,
        """select v.text_content from sources s join source_versions v
        on v.source_id=s.id and v.version=s.current_version where s.id=:id""",
        {"id": source_id},
    )
    return (row["text_content"] or "") if row else ""


async def source_link(conn: Connection, source_id: str) -> dict[str, Any] | None:
    return await one(conn, "select * from joplin_links where source_id=:id", {"id": source_id})


async def catalog_item(conn: Connection, ident: str) -> dict[str, Any] | None:
    return await one(conn, "select * from joplin_catalog where item_id=:id", {"id": ident})


async def update_ocr_item_data(conn: Connection, item: Item) -> None:
    await execute(
        conn,
        "update joplin_catalog set item_data=:data where item_id=:id and origin='ocr'",
        {"id": item.id, "data": item.dump()},
    )


async def mark_all(conn: Connection) -> None:
    await execute(conn, "update joplin_catalog set dirty=1")
    await enqueue_projection(conn)


async def set_folder(conn: Connection, ident: str, *, derived: bool) -> None:
    column = "derived_folder_id" if derived else "folder_id"
    await execute(conn, f"update joplin_state set {column}=:id", {"id": ident})


async def scan_done(conn: Connection) -> None:
    await execute(conn, "update joplin_state set last_scan=systimestamp")
    await execute(
        conn,
        "delete from joplin_history where superseded_at<systimestamp-numtodsinterval(:days,'DAY')",
        {"days": JoplinSettings().joplin_history_days},
    )


async def set_enabled(conn: Connection, enabled: bool) -> None:
    await execute(conn, "update joplin_state set enabled=:e", {"e": int(enabled)})


async def revoke_tokens(conn: Connection) -> None:
    await execute(
        conn,
        """update access_tokens t set revoked_at=coalesce(revoked_at,systimestamp)
        where json_exists(t.scopes,'$[*]?(@ == "joplin")')""",
    )


async def wipe(conn: Connection, generation: str) -> None:
    await state(conn, lock=True)
    await revoke_tokens(conn)
    # Keep one-shot imported sources; retire only the sync side.
    await execute(
        conn,
        """update sources set deleted_at=systimestamp,enabled=0
        where publisher_document_id is null and id in
        (select l.source_id from joplin_links l join joplin_catalog c on c.item_id=l.item_id
        where c.origin='sync')""",
    )
    await execute(conn, "delete from joplin_history")
    await execute(conn, "delete from joplin_files")
    await execute(
        conn,
        "delete from joplin_links where item_id in (select item_id from "
        "joplin_catalog where origin='sync')",
    )
    await execute(conn, "delete from joplin_catalog where origin='sync'")
    await execute(
        conn,
        """update joplin_state set enabled=0,generation=:g,folder_id=null,
        derived_folder_id=null,last_seq=last_seq+1""",
        {"g": generation},
    )


async def counts(conn: Connection) -> dict[str, Any]:
    types = await rows(
        conn, "select item_type,count(*) n from joplin_files where deleted=0 group by item_type"
    )
    reasons = await rows(
        conn,
        "select skip_reason,count(*) n from joplin_catalog where skip_reason "
        "is not null group by skip_reason",
    )
    backlog = await one(conn, "select count(*) n from joplin_catalog where dirty=1")
    return {
        "items_by_type": {str(r["item_type"] or "aux"): r["n"] for r in types},
        "skipped": {r["skip_reason"]: r["n"] for r in reasons},
        "projection_backlog": backlog["n"] if backlog else 0,
    }


async def export_sources(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select s.*,l.item_id from sources s left join joplin_links l
        on l.source_id=s.id where s.kind='note' and s.deleted_at is null order by s.id""",
    )


async def status_catalog(conn: Connection) -> list[dict[str, Any]]:
    """Status needs the folder graph and flags, never note bodies or resource OCR text."""
    result = await rows(
        conn,
        """select c.item_id,c.item_type,c.deleted,c.origin,
        json_value(c.item_data,'$.title' returning clob) title,
        json_value(c.item_data,'$.props.parent_id') parent_id,
        json_value(c.item_data,'$.props.deleted_time') deleted_time,
        json_value(c.item_data,'$.props.encryption_applied') encrypted,
        json_value(c.item_data,'$.props.is_locked') locked from joplin_catalog c""",
    )
    for row in result:
        row["item_data"] = Item(
            row["item_id"],
            row["item_type"],
            row["title"] or "",
            "",
            {
                "parent_id": row["parent_id"] or "",
                "deleted_time": row["deleted_time"] or "0",
                "encryption_applied": row["encrypted"] or "0",
                "is_locked": row["locked"] or "0",
            },
        ).dump()
    return result


async def remove_ocr(conn: Connection, ident: str) -> None:
    await execute(
        conn, "delete from joplin_catalog where item_id=:id and origin='ocr'", {"id": ident}
    )


async def pending_details(conn: Connection, limit: int) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select c.*,l.source_id,l.content_key,s.deleted_at source_deleted,
        s.metadata source_metadata from joplin_catalog c
        left join joplin_links l on l.item_id=c.item_id left join sources s on s.id=l.source_id
        where c.dirty=1 order by c.item_id fetch first :n rows only""",
        {"n": limit},
    )


async def metadata_batch(conn: Connection, values: list[dict[str, Any]]) -> None:
    from glm.db.sql import executemany

    await executemany(
        conn,
        """update sources set metadata=:metadata,origin_uri=:origin_uri,
        updated_at=systimestamp where id=:id and publisher_document_id is null""",
        [{k: r[k] for k in ("id", "metadata", "origin_uri")} for r in values],
        {"metadata": oracledb.DB_TYPE_JSON},
    )
    await executemany(
        conn,
        "update joplin_catalog set dirty=0,skip_reason=null where item_id=:id",
        [{"id": r["item_id"]} for r in values],
    )


async def finish_import(conn: Connection, job: Job, result: dict[str, Any]) -> None:
    """Commit a replay receipt with input disposal; worker completion may safely retry."""
    await ingestion.lock_notebook(conn)
    if not await execute(
        conn,
        f"update jobs set result=:r where {jobs.OWNED}",
        {**jobs.ownership(job), "r": {"joplin_import_receipt": result}},
    ):
        raise jobs.LeaseLost(job.id)
    # Job payload references have no FK. Keep input while another import still needs it;
    # blobs.release separately protects every relational child, including pending ingestion.
    pending = await one(
        conn,
        """select id from jobs j where j.id<>:job_id and j.kind='joplin.import'
        and j.state in ('queued','running') and json_value(j.payload,'$.raw_sha256')=:sha
        and (j.result is null or not json_exists(j.result,'$.joplin_import_receipt'))
        fetch first 1 rows only""",
        {"sha": job.payload["raw_sha256"], "job_id": job.id},
    )
    if pending is None:
        await blobs.release(conn, [job.payload["raw_sha256"]])
