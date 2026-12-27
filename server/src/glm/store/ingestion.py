"""Ingestion request fencing, API projections and re-embedding queries. No commits here."""

import json
from typing import Any

from glm.db.sql import Connection, execute, executemany, identifier, one, pagination, rows
from glm.dto import Job, ScheduleSpec, Source, SourceCreate, SourceFilters, SourcePatch, new_id, now
from glm.store import blobs, chunks, jobs, publish, publish_control, schedules, sources, vectors


class RawReleased(LookupError):
    """The original bytes of a superseded URL version were released by retention."""


async def lock_notebook(conn: Connection) -> None:
    """Take the source-writer lock before inserting a potentially shared blob."""
    await one(conn, "select id from notebook for update")


async def lock_source(
    conn: Connection, source_id: str, *, include_deleted: bool = False
) -> dict[str, Any]:
    await publish_control.lock_source(conn, source_id)
    row = await one(
        conn,
        "select * from sources where id=:id and (deleted_at is null or :deleted=1) for update",
        {"id": source_id, "deleted": int(include_deleted)},
    )
    if row is None:
        raise KeyError(source_id)
    return row


async def defer_reprocess(conn: Connection, source_id: str, actor: str | None) -> Job | None:
    """Called under lock_source. A publisher always rebuilds, even for identical text."""
    if pending := await publish.pending_job(conn, source_id):
        return pending
    # The worker commits ready under the same lock before completing its job.
    # After that commit it can no longer see a new request: enqueue normally.
    row = await one(
        conn,
        """select j.* from sources s
        join jobs j on j.id=s.latest_ingest_job
        join source_ingest_requests r on r.job_id=j.id and r.source_id=s.id
        left join source_versions v on v.source_id=s.id and v.version=s.current_version
        where s.id=:source_id and s.deleted_at is null and s.status<>'ready'
        and j.state in ('queued','running')
        and (
          (r.raw_sha256 is null and json_value(j.payload,'$.reason') in ('create','refresh'))
          or (
            r.raw_sha256 is not null
            and (
              s.current_version is null
              or coalesce(v.raw_sha256,v.raw_content_sha256) is null
              or r.raw_sha256<>coalesce(v.raw_sha256,v.raw_content_sha256)
            )
          )
        )""",
        {"source_id": source_id},
    )
    if not row:
        return None
    await execute(
        conn,
        """update source_ingest_requests set reprocess_by=:actor
        where job_id=:j and reprocess_by is null""",
        {"j": row["id"], "actor": actor or "system:reprocess"},
    )
    return Job.model_validate(row)


async def deferred_reprocess_actor(conn: Connection, job_id: str) -> str | None:
    row = await one(
        conn,
        "select reprocess_by from source_ingest_requests where job_id=:j",
        {"j": job_id},
    )
    return row["reprocess_by"] if row else None


async def record_request(conn: Connection, job: Job) -> None:
    source_id = job.payload["source_id"]
    await execute(
        conn,
        """merge into source_ingest_requests r using (select :j id from dual) s
        on (r.job_id=s.id) when not matched then insert(job_id,source_id,raw_sha256)
        values(:j,:s,:h)""",
        {"j": job.id, "s": source_id, "h": job.payload.get("raw_sha256")},
    )
    await execute(
        conn,
        """update sources set latest_ingest_job=:j,status='pending',status_detail=null,
        updated_at=systimestamp where id=:s""",
        {"j": job.id, "s": source_id},
    )
    await ensure_maintain_schedule(conn)


async def fence(conn: Connection, job: Job) -> Source | None:
    # Match add_version / switch_active lock ordering, then fence the worker attempt.
    await one(conn, "select id from notebook for update")
    row = await one(
        conn,
        """select * from sources s where id=:s and deleted_at is null
        and not exists(select 1 from publish_receipts r
          join publish_documents d on d.id=r.document_id where r.job_id=:j
          and (d.hold_reason is not null or d.revision<>r.revision or d.source_id<>s.id))
        for update""",
        {"s": job.payload["source_id"], "j": job.id},
    )
    if not row or row["latest_ingest_job"] != job.id:
        return None
    owned = await one(
        conn, "select id from jobs where " + jobs.OWNED + " for update", jobs.ownership(job)
    )
    if not owned:
        raise jobs.LeaseLost(job.id)
    return Source.model_validate(row)


async def retain_raw(conn: Connection, job_id: str, raw_sha256: str) -> None:
    await execute(
        conn,
        "update source_ingest_requests set raw_sha256=:h where job_id=:j",
        {"h": raw_sha256, "j": job_id},
    )


async def version(conn: Connection, source_id: str, number: int | None = None) -> dict[str, Any]:
    row = await one(
        conn,
        """select v.*,b.byte_size raw_bytes,b.media_type raw_media_type
        from source_versions v join sources s on s.id=v.source_id
        left join blobs b on b.sha256=v.raw_sha256 where s.id=:s and s.deleted_at is null
        and v.version=coalesce(cast(:v as number),s.current_version)""",
        {"s": source_id, "v": number},
    )
    if row is None:
        raise KeyError(source_id)
    return row


async def version_identity(conn: Connection, source_id: str, version: int) -> dict[str, Any] | None:
    """Read the digest and length without loading a potentially large CLOB."""
    return await one(
        conn,
        """select version,content_sha256,char_count
        from source_versions where source_id=:id and version=:version""",
        {"id": source_id, "version": version},
    )


async def bounded_version_text(
    conn: Connection, source_id: str, version: int, digest: str, maximum: int
) -> str | None:
    row = await one(
        conn,
        """select text_content from source_versions where source_id=:id and version=:version
        and content_sha256=:digest and char_count <= :maximum""",
        {"id": source_id, "version": version, "digest": digest, "maximum": maximum},
    )
    return row["text_content"] if row else None


async def versions(conn: Connection, source_id: str) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select v.version,v.content_sha256,v.extractor,v.char_count,v.token_estimate,
        v.created_at,v.raw_released_at,
        case when v.version=s.current_version then 1 else 0 end is_current
        from source_versions v join sources s on s.id=v.source_id
        where s.id=:s and s.deleted_at is null order by v.version desc""",
        {"s": source_id},
    )


PROJECTION = f"""select s.*, {sources.PUBLISHER},v.char_count,v.token_estimate,
 (select count(*) from chunks c where c.source_id=s.id and c.version=s.current_version) chunk_count,
 coalesce(b.byte_size,pb.byte_size,0) raw_bytes,
 j.id job_id,j.state job_state,j.progress job_progress
 from sources s left join source_versions v on v.source_id=s.id and v.version=s.current_version
 left join blobs b on b.sha256=v.raw_sha256
 left join source_ingest_requests r on r.job_id=s.latest_ingest_job
 left join blobs pb on pb.sha256=r.raw_sha256
 left join jobs j on j.id=s.latest_ingest_job and j.state in ('queued','running')"""


def project(row: dict[str, Any]) -> dict[str, Any]:
    result = Source.model_validate(row).model_dump(mode="json", exclude={"deleted_at"})
    result["stats"] = {
        key: row.get(key) or 0
        for key in ("char_count", "token_estimate", "chunk_count", "raw_bytes")
    }
    result["job"] = (
        {"id": row["job_id"], "state": row["job_state"], "progress": row["job_progress"]}
        if row["job_id"] and row["status"] in {"pending", "processing"}
        else None
    )
    return result


async def detail(conn: Connection, source_id: str) -> dict[str, Any]:
    row = await one(conn, PROJECTION + " where s.id=:s and s.deleted_at is null", {"s": source_id})
    if row is None:
        raise KeyError(source_id)
    return project(row)


async def listing(
    conn: Connection, filters: SourceFilters, q: str | None, limit: int, cursor: str | None
) -> dict[str, Any]:
    binds = pagination(limit, cursor)
    sql = PROJECTION + " where s.deleted_at is null and (:page_cursor is null or s.id<:page_cursor)"
    for key, value in filters.model_dump(exclude_none=True).items():
        sql += f" and s.{key}=:{key}"
        binds[key] = int(value) if isinstance(value, bool) else value
    if q is not None:
        sql += " and instr(lower(s.title),lower(:q))>0"
        binds["q"] = q
    result = await rows(conn, sql + " order by s.id desc fetch first :page_limit rows only", binds)
    return {
        "items": [project(r) for r in result[:limit]],
        "next_cursor": result[limit - 1]["id"] if len(result) > limit else None,
    }


async def patch(conn: Connection, source_id: str, value: SourcePatch) -> Source:
    row = await lock_source(conn, source_id)
    merged = dict(row["metadata"])
    if value.metadata is not None:
        merged.update(value.metadata)
    if (
        value.title is not None
        and value.title.strip()
        and (value.metadata is None or "title_origin" not in value.metadata)
    ):
        merged["title_origin"] = "given"
    if value.metadata is not None or value.title is not None:
        value = value.model_copy(update={"metadata": merged})
    return await sources.update(conn, source_id, value)


async def duplicate_create(
    conn: Connection, value: SourceCreate, raw_sha256: str | None
) -> tuple[Source, bool]:
    # Serialize only the short creation transaction; supports concurrent identical uploads.
    await one(conn, "select id from notebook for update")
    identity = [
        value.provenance,
        "url" if value.kind == "url" else "raw",
        value.origin_uri if value.kind == "url" else raw_sha256,
    ]
    # Compare current requests, including sources created by gateway store calls.
    # Historical bytes of edited notes must not cause false duplicates.
    predicate = (
        "s.origin_uri=:identity"
        if value.kind == "url"
        else """(exists(select 1 from source_ingest_requests r where r.job_id=s.latest_ingest_job
        and r.raw_sha256=:identity) or (s.latest_ingest_job is null and exists
        (select 1 from source_versions v where v.source_id=s.id and v.version=s.current_version
        and v.raw_sha256=:identity)))"""
    )
    binds = {"identity": identity[2], "p": value.provenance}
    row = await one(
        conn,
        "select s.* from sources s where s.deleted_at is null and s.publisher_document_id is null "
        "and s.provenance=:p and " + predicate + " order by s.id fetch first 1 row only",
        binds,
    )
    if row:
        return Source.model_validate(row), True
    source = await sources.create(conn, value)
    return source, False


async def delete(
    conn: Connection,
    source_id: str,
    purge: bool,
    *,
    publisher: bool = False,
    actor: str = "system:source",
) -> None:
    await one(conn, "select id from notebook for update")
    if not publisher:
        await publish_control.hold_source(conn, source_id, "owner_deleted", actor)
    await lock_source(conn, source_id, include_deleted=purge)
    await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null
        where id in (select job_id from source_ingest_requests where source_id=:s)
        and state in ('queued','running')""",
        {"s": source_id},
    )
    if not purge:
        await sources.soft_delete(conn, source_id, publisher=True)
        return
    # Collect candidates first; retain bytes still referenced by another version/request.
    hashes = await rows(
        conn,
        """select raw_sha256 h from source_versions where source_id=:s
        union select raw_sha256 from source_ingest_requests where source_id=:s""",
        {"s": source_id},
    )
    await sources.hard_delete(conn, source_id, publisher=True)
    await blobs.release(conn, [r["h"] for r in hashes if r["h"]])


async def raw_info(conn: Connection, source_id: str, number: int | None) -> dict[str, Any]:
    if number is not None:
        ver = await version(conn, source_id, number)
        if ver.get("raw_released_at") is not None and not ver.get("raw_sha256"):
            raise RawReleased(source_id)
        if not ver.get("raw_sha256") or ver.get("raw_bytes") is None:
            raise KeyError(source_id)
        return ver
    row = await one(
        conn,
        """select coalesce(v.raw_sha256,r.raw_sha256) raw_sha256,
        v.raw_released_at,b.byte_size raw_bytes,b.media_type raw_media_type from sources s
        left join source_versions v on v.source_id=s.id and v.version=s.current_version
        left join source_ingest_requests r on r.job_id=s.latest_ingest_job
          and s.publisher_document_id is null
        left join blobs b on b.sha256=coalesce(v.raw_sha256,r.raw_sha256)
        where s.id=:s and s.deleted_at is null""",
        {"s": source_id},
    )
    if row is None:
        raise KeyError(source_id)
    if row.get("raw_released_at") is not None and not row.get("raw_sha256"):
        raise RawReleased(source_id)
    if not row.get("raw_sha256") or row.get("raw_bytes") is None:
        raise KeyError(source_id)
    return row


async def chunk_page(
    conn: Connection, source_id: str, number: int, limit: int, cursor: str | None
) -> dict[str, Any]:
    binds = pagination(limit, cursor)
    result = await rows(
        conn,
        chunks.SELECT
        + """ where c.source_id=:s and c.version=:v
        and (:page_cursor is null or c.ordinal>(select ordinal from chunks where id=:page_cursor
        and source_id=:s and version=:v)) order by c.ordinal fetch first :page_limit rows only""",
        {**binds, "s": source_id, "v": number},
    )
    return {
        "items": [{**r, "text": r["text_content"]} for r in result[:limit]],
        "next_cursor": result[limit - 1]["id"] if len(result) > limit else None,
    }


async def has_missing_embeddings(conn: Connection, set_id: str) -> bool:
    """Restore probes before forward migrations. Use only 001 columns, even for the projection."""
    item = await vectors.get_set(conn, set_id)
    missing = await one(
        conn,
        f"""select 1 from chunks c join sources s on s.id=c.source_id
        where c.is_current=1 and s.deleted_at is null
        and not exists(select 1 from {identifier(item.table_name)} v where v.chunk_id=c.id)
        fetch first 1 row only""",
    )
    return missing is not None


async def missing_embeddings(
    conn: Connection, set_id: str, limit: int = 16
) -> list[dict[str, Any]]:
    item = await vectors.get_set(conn, set_id)
    return await rows(
        conn,
        chunks.SELECT
        + f""" where c.is_current=1 and s.deleted_at is null
        and not exists(select 1 from {identifier(item.table_name)} v where v.chunk_id=c.id)
        order by c.id fetch first :n rows only""",
        {"n": limit},
    )


async def write_reembed_batch(
    conn: Connection, set_id: str, ids: list[str], embeddings: list[list[float]]
) -> None:
    await one(conn, "select id from notebook for update")
    existing = {
        r["id"]
        for r in await rows(
            conn,
            """select id from chunks where id in
        (select id from json_table(:ids, '$[*]' columns(id varchar2(26) path '$')))""",
            {"ids": json.dumps(ids)},
        )
    }
    pairs = [(i, v) for i, v in zip(ids, embeddings, strict=True) if i in existing]
    await vectors.write(conn, set_id, [i for i, _ in pairs], [v for _, v in pairs])


async def finish_reembed(conn: Connection, set_id: str, old_id: str, job: Job) -> bool:
    from glm.store import learn_content

    await one(conn, "select id from notebook for update")
    if not await one(
        conn, "select id from jobs where " + jobs.OWNED + " for update", jobs.ownership(job)
    ):
        raise jobs.LeaseLost(job.id)
    active = await vectors.active(conn)
    if active.id == set_id:
        return True
    if active.id != old_id:
        raise ValueError("Active embedding set changed during re-embedding; retry a new job")
    if await missing_embeddings(conn, set_id, 1):
        return False
    if await learn_content.missing_gap_embeddings(conn, set_id, 1):
        return False
    await learn_content.activate_gap_embeddings(conn, set_id)
    await vectors.switch_active(conn, set_id)
    return True


async def embedding_progress(conn: Connection, set_id: str) -> tuple[int, int]:
    item = await vectors.get_set(conn, set_id)
    row = await one(
        conn,
        f"""select count(*) total,count(v.chunk_id) completed
        from chunks c join sources s on s.id=c.source_id
        left join {identifier(item.table_name)} v on v.chunk_id=c.id
        where c.is_current=1 and s.deleted_at is null""",
    )
    assert row is not None
    return row["completed"], row["total"]


async def raw_media_type(conn: Connection, sha: str, media: str) -> None:
    await execute(conn, "update blobs set media_type=:m where sha256=:h", {"m": media, "h": sha})


async def mark_derived(conn: Connection, source_id: str) -> None:
    """Record that a model authored this source; used by producers such as the Joplin gateway."""
    await execute(
        conn,
        "update sources set provenance='derived' where id=:s and publisher_document_id is null",
        {"s": source_id},
    )


async def reprocess_snapshot(conn: Connection) -> dict[str, Any]:
    row = await one(
        conn, "select max(id) upper_id,count(*) total from sources where deleted_at is null"
    )
    assert row is not None
    return row


async def original_media(conn: Connection, source_id: str, raw_sha256: str) -> str | None:
    """Recover the producer's declaration, before a former sniffer changed source.media_type."""
    row = await one(
        conn,
        """select json_value(j.payload,'$.media_type') media_type
        from source_ingest_requests r join jobs j on j.id=r.job_id
        join sources s on s.id=r.source_id
        where r.source_id=:s and r.raw_sha256=:h
        and (s.publisher_document_id is null or j.state='succeeded')
        and json_value(j.payload,'$.reason') in ('create','update')
        and json_value(j.payload,'$.media_type') is not null
        order by j.id desc fetch first 1 row only""",
        {"s": source_id, "h": raw_sha256},
    )
    return row["media_type"] if row else None


MAINTAIN_SCHEDULE_SQL = """merge into schedules t using (select 'ingest.maintain' name from dual) s
    on (t.name=s.name) when not matched then
    insert(id,name,kind,spec,payload,enabled,next_run_at)
    values(:maintain_id,'ingest.maintain','ingest.maintain',:maintain_spec,
           :maintain_payload,1,:maintain_next)"""


def maintain_schedule_binds() -> dict[str, Any]:
    """Shared with the publisher's batched enqueue; never reset an existing schedule."""
    spec = ScheduleSpec(daily_at="03:30")
    return {
        "maintain_id": new_id(),
        "maintain_spec": spec.model_dump(exclude_none=True),
        "maintain_payload": {},
        "maintain_next": schedules.next_run(spec, now()),
    }


async def ensure_maintain_schedule(conn: Connection) -> None:
    await execute(conn, MAINTAIN_SCHEDULE_SQL, maintain_schedule_binds())


async def maintain_totals(conn: Connection, keep_days: int) -> dict[str, int]:
    row = await one(
        conn,
        """select
            (select count(*) from chunks c left join sources s on s.id=c.source_id
             where c.is_current=0 or s.id is null or s.current_version is null
                or c.version<>s.current_version) as passages,
            case when :days > 0 then (
                select count(*) from source_versions v join sources s on s.id=v.source_id
                where s.deleted_at is null and s.kind='url' and s.current_version is not null
                  and v.version<>s.current_version and v.raw_sha256 is not null
                  and exists(select 1 from source_versions newer
                    where newer.source_id=v.source_id and newer.version=v.version+1
                    and newer.created_at <= systimestamp-numtodsinterval(:days,'DAY'))
            ) else 0 end as originals
        from dual""",
        {"days": max(0, int(keep_days))},
    )
    assert row is not None
    return {"passages": int(row["passages"] or 0), "originals": int(row["originals"] or 0)}


async def maintain_passages_batch(conn: Connection, limit: int = 100) -> dict[str, int]:
    batch = await rows(
        conn,
        """select c.id, c.text_content
        from chunks c
        left join sources s on s.id=c.source_id
        where c.is_current=0 or s.id is null or s.current_version is null
           or c.version<>s.current_version
        order by c.id
        fetch first :limit rows only""",
        {"limit": max(1, int(limit))},
    )
    if not batch:
        return {"passages_rows": 0, "passages_bytes": 0, "vectors_rows": 0, "vectors_bytes": 0}
    ids = [r["id"] for r in batch]
    ids_json = json.dumps(ids)
    vectors_rows = 0
    vectors_bytes = 0
    for item in await vectors.list_sets(conn):
        if item.lifecycle != "ready":
            continue
        row = await one(
            conn,
            f"""select count(*) n from {identifier(item.table_name)} v
            join chunks c on c.id=v.chunk_id
            left join sources s on s.id=c.source_id
            where v.chunk_id in (
                select id from json_table(:ids, '$[*]' columns(id varchar2(26) path '$'))
            )
            and (
                c.is_current=0 or s.id is null or s.current_version is null
                or c.version<>s.current_version
            )""",
            {"ids": ids_json},
        )
        n = int(row["n"] or 0) if row else 0
        vectors_rows += n
        vectors_bytes += n * item.dims * 4
    passages_bytes = sum(len((r["text_content"] or "").encode("utf-8")) for r in batch)
    deleted = await execute(
        conn,
        """delete from chunks c
        where c.id in (select id from json_table(:ids, '$[*]' columns(id varchar2(26) path '$')))
        and (
            c.is_current=0
            or not exists (
                select 1 from sources s
                where s.id=c.source_id and s.current_version=c.version
            )
        )""",
        {"ids": ids_json},
    )
    return {
        "passages_rows": deleted,
        "passages_bytes": passages_bytes if deleted == len(batch) else 0,
        "vectors_rows": vectors_rows,
        "vectors_bytes": vectors_bytes,
    }


async def maintain_originals_batch(
    conn: Connection, keep_days: int, limit: int = 100
) -> dict[str, int]:
    if keep_days <= 0:
        return {"originals_rows": 0, "originals_bytes": 0, "versions_released": 0}
    expired = await rows(
        conn,
        """select v.source_id, v.version, v.raw_sha256
        from source_versions v
        join sources s on s.id=v.source_id
        where s.deleted_at is null
          and s.kind='url'
          and s.current_version is not null
          and v.version<>s.current_version
          and v.raw_sha256 is not null
          and exists(select 1 from source_versions newer
            where newer.source_id=v.source_id and newer.version=v.version+1
            and newer.created_at <= systimestamp-numtodsinterval(:days,'DAY'))
        order by v.source_id, v.version
        fetch first :limit rows only""",
        {"days": int(keep_days), "limit": max(1, int(limit))},
    )
    # Completed fetches can have different raw bytes but identical extracted text,
    # hence no version of their own. Retain these for the same window, then detach.
    requests = await rows(
        conn,
        """select r.job_id,r.raw_sha256 from source_ingest_requests r
        join sources s on s.id=r.source_id join jobs j on j.id=r.job_id
        where s.kind='url' and s.current_version is not null
        and r.raw_sha256 is not null and j.state in ('succeeded','failed','cancelled')
        and coalesce(j.finished_at,j.created_at)<=systimestamp-numtodsinterval(:days,'DAY')
        order by r.job_id fetch first :limit rows only""",
        {"days": int(keep_days), "limit": max(1, int(limit))},
    )
    if not expired and not requests:
        return {"originals_rows": 0, "originals_bytes": 0, "versions_released": 0}
    hashes = sorted({r["raw_sha256"] for r in [*expired, *requests] if r["raw_sha256"]})
    hashes_json = json.dumps(hashes)
    sizes = {
        r["sha256"]: int(r["byte_size"] or 0)
        for r in await rows(
            conn,
            """select sha256, byte_size from blobs
            where sha256 in (
                select h from json_table(:hashes, '$[*]' columns(h varchar2(64) path '$'))
            )""",
            {"hashes": hashes_json},
        )
    }
    versions_released = await executemany(
        conn,
        """update source_versions v
            set raw_content_sha256=coalesce(raw_content_sha256,raw_sha256),
            raw_sha256=null, raw_released_at=systimestamp
            where v.source_id=:s and v.version=:v and v.raw_sha256 is not null
            and exists (
                select 1 from sources s
                where s.id=v.source_id
                  and s.deleted_at is null
                  and s.kind='url'
                  and s.current_version is not null
                  and s.current_version<>v.version
            )""",
        [{"s": item["source_id"], "v": item["version"]} for item in expired],
    )
    await executemany(
        conn,
        """update source_ingest_requests req
            set raw_sha256=null
            where req.source_id=:s and req.raw_sha256=:h
            and not exists (
                select 1 from source_versions v
                where v.source_id=:s and v.raw_sha256=:h
            )
            and not exists (
                select 1 from jobs j
                where j.id=req.job_id and j.state in ('queued','running')
            )""",
        [{"s": item["source_id"], "h": item["raw_sha256"]} for item in expired],
    )
    requests_released = await executemany(
        conn,
        """update source_ingest_requests r set raw_sha256=null where job_id=:j
        and exists(select 1 from jobs j where j.id=r.job_id
                   and j.state in ('succeeded','failed','cancelled'))""",
        [{"j": r["job_id"]} for r in requests],
    )
    await blobs.release(conn, hashes)
    remaining = {
        r["sha256"]
        for r in await rows(
            conn,
            """select sha256 from blobs
            where sha256 in (
                select h from json_table(:hashes, '$[*]' columns(h varchar2(64) path '$'))
            )""",
            {"hashes": hashes_json},
        )
    }
    freed = [h for h in hashes if h in sizes and h not in remaining]
    return {
        "originals_rows": len(freed),
        "originals_bytes": sum(sizes[h] for h in freed),
        "versions_released": versions_released,
        "requests_released": requests_released,
    }


# Shared predicates for a read-only maintenance preview. Aliases are local to each query.
EXPIRED_VERSION = """exists(select 1 from sources s where s.id=v.source_id
    and s.deleted_at is null and s.kind='url' and s.current_version<>v.version)
    and exists(select 1 from source_versions n where n.source_id=v.source_id
    and n.version=v.version+1 and n.created_at<=systimestamp-numtodsinterval(:days,'DAY'))"""
EXPIRED_REQUEST = f"""exists(select 1 from sources s join jobs j on j.id=r.job_id
    where s.id=r.source_id and s.kind='url' and s.current_version is not null
    and j.state in ('succeeded','failed','cancelled')
    and (coalesce(j.finished_at,j.created_at)<=systimestamp-numtodsinterval(:days,'DAY')
      or (exists(select 1 from source_versions v where v.source_id=r.source_id
          and v.raw_sha256=r.raw_sha256 and {EXPIRED_VERSION})
      and not exists(select 1 from source_versions v where v.source_id=r.source_id
          and v.raw_sha256=r.raw_sha256 and not ({EXPIRED_VERSION})))) )"""
STALE_PASSAGE = """(c.is_current=0 or not exists(select 1 from sources s
    where s.id=c.source_id and s.current_version=c.version))"""


async def maintain_dry_run(conn: Connection, keep_days: int) -> dict[str, Any]:
    p_rows = p_bytes = v_rows = v_bytes = 0
    # Stream text only to measure UTF-8 bytes; never acquire row locks or delete.
    with conn.cursor() as cursor:
        await cursor.execute("select text_content from chunks c where " + STALE_PASSAGE)
        while batch := await cursor.fetchmany(100):
            p_rows += len(batch)
            p_bytes += sum(len((r[0] or "").encode("utf-8")) for r in batch)
    if p_rows:
        for item in await vectors.list_sets(conn):
            if item.lifecycle != "ready":
                continue
            row = await one(
                conn,
                f"select count(*) n from {identifier(item.table_name)} v "
                "join chunks c on c.id=v.chunk_id where " + STALE_PASSAGE,
            )
            count = int(row["n"]) if row else 0
            v_rows += count
            v_bytes += count * item.dims * 4
    originals = {"rows": 0, "bytes": 0}
    if keep_days > 0:
        referrers = await rows(
            conn,
            """select c.table_name,cc.column_name
            from user_constraints c join user_cons_columns cc
            on cc.constraint_name=c.constraint_name
            join user_constraints p on p.constraint_name=c.r_constraint_name
            where c.constraint_type='R' and p.table_name='BLOBS'""",
        )
        predicates = []
        for ref in referrers:
            table, column = identifier(ref["table_name"]), identifier(ref["column_name"])
            if table == "SOURCE_VERSIONS":
                predicates.append(
                    "not exists(select 1 from source_versions v where "
                    f"v.{column}=b.sha256 and not ({EXPIRED_VERSION}))"
                )
            elif table == "SOURCE_INGEST_REQUESTS":
                predicates.append(
                    "not exists(select 1 from source_ingest_requests r where "
                    f"r.{column}=b.sha256 and not ({EXPIRED_REQUEST}))"
                )
            else:
                predicates.append(f"not exists(select 1 from {table} r where r.{column}=b.sha256)")
        candidate = (
            "(exists(select 1 from source_versions v where v.raw_sha256=b.sha256 and "
            + EXPIRED_VERSION
            + ") or exists(select 1 from source_ingest_requests r "
            "where r.raw_sha256=b.sha256 and " + EXPIRED_REQUEST + "))"
        )
        row = await one(
            conn,
            "select count(*) n,coalesce(sum(b.byte_size),0) bytes from blobs b where "
            + candidate
            + " and "
            + " and ".join(predicates),
            {"days": keep_days},
        )
        if row:
            originals = {"rows": int(row["n"]), "bytes": int(row["bytes"])}
    return {
        "dry_run": True,
        "passages": {"rows": p_rows, "bytes": p_bytes},
        "vectors": {"rows": v_rows, "bytes": v_bytes},
        "originals": originals,
    }


async def text_index_needs_optimization(conn: Connection) -> bool:
    return await one(conn, 'select 1 n from "DR$CHUNKS_TEXT_IDX$N" where rownum=1') is not None


async def optimize_text_index(
    conn: Connection, maxtime_minutes: int = 1, *, rebuild: bool = False
) -> None:
    await execute(
        conn,
        """begin
         ctx_ddl.optimize_index('CHUNKS_TEXT_IDX', 'FULL', maxtime => :maxtime);
        end;""",
        {"maxtime": max(1, int(maxtime_minutes))},
    )
    # Keep the keyword for callers of the review-round implementation. A daily
    # maintenance operation must never perform an unbounded REBUILD.
