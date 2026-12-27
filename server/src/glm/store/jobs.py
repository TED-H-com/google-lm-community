"""Lease-based queue. Callers commit every claim/heartbeat/completion immediately.

A running attempt is identified by (id, locked_by, attempts), preventing stale workers
from completing a reclaimed job. Claim uses an open SKIP LOCKED cursor, never FETCH FIRST.
"""

import json
from collections.abc import Collection
from datetime import datetime, timedelta

from glm.db import events
from glm.db.sql import Connection, error_code, execute, one, pagination, rows
from glm.dto import Job, JobState, JsonObject, Page, new_id, now


class LeaseLost(RuntimeError):
    """Attempt no longer owns an unexpired lease (including cancellation)."""


async def get(conn: Connection, job_id: str) -> Job | None:
    row = await one(conn, "select * from jobs where id=:id", {"id": job_id})
    return Job.model_validate(row) if row else None


async def enqueue(
    conn: Connection,
    kind: str,
    payload: JsonObject | None = None,
    *,
    priority: int = 0,
    run_after: datetime | None = None,
    max_attempts: int = 3,
    dedupe_key: str | None = None,
    created_by: str | None = None,
) -> Job:
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    if kind == "source.ingest":
        from glm.store.ingestion import lock_source

        await lock_source(conn, (payload or {})["source_id"])
    events.queued(conn)
    job_id = new_id()
    try:
        await execute(
            conn,
            """insert into jobs
            (id,kind,payload,priority,run_after,max_attempts,dedupe_key,created_by)
            values(:id,:k,:p,:priority,:after,:attempts,:dedupe,:actor)""",
            {
                "id": job_id,
                "k": kind,
                "p": payload or {},
                "priority": priority,
                "after": run_after or now(),
                "attempts": max_attempts,
                "dedupe": dedupe_key,
                "actor": created_by,
            },
        )
    except Exception as exc:
        if error_code(exc) != 1 or not dedupe_key:
            raise
        row = await one(
            conn,
            """select * from jobs where dedupe_key=:d
            and state in ('queued','running')""",
            {"d": dedupe_key},
        )
        if (
            row is not None
            and kind == row["kind"] == "source.ingest"
            and payload
            and payload.get("raw_sha256") is not None
            and payload.get("media_type")
            and row["payload"].get("media_type")
            and row["payload"].get("source_id") == payload.get("source_id")
            and row["payload"].get("raw_sha256") == payload.get("raw_sha256")
            and row["payload"].get("media_type") != payload.get("media_type")
        ):
            # A worker may claim the old job after the first read. Lock it and
            # check its state again so only a still-queued request is replaced.
            row = await one(conn, "select * from jobs where id=:id for update", {"id": row["id"]})
            if row is not None and row["state"] == "queued":
                await cancel(conn, row["id"])
                row = None
            elif row is not None and row["state"] != "running":
                row = None
        if row is None:
            # The competing job completed or was superseded; try the insert again.
            return await enqueue(
                conn,
                kind,
                payload,
                priority=priority,
                run_after=run_after,
                max_attempts=max_attempts,
                dedupe_key=dedupe_key,
                created_by=created_by,
            )
        result = Job.model_validate(row)
        if kind == "source.ingest":
            from glm.store.ingestion import record_request

            await record_request(conn, result)
        return result
    result = await get(conn, job_id)
    assert result is not None
    if kind == "source.ingest":
        from glm.store.ingestion import record_request

        await record_request(conn, result)
    return result


async def list_jobs(
    conn: Connection,
    *,
    state: JobState | None = None,
    limit: int = 50,
    cursor: str | None = None,
    supported_kinds: Collection[str] | None = None,
    newest_first: bool = False,
) -> Page[Job]:
    binds = {**pagination(limit, cursor), "state": state}
    comparison, direction = ("<", "desc") if newest_first else (">", "asc")
    result = await rows(
        conn,
        f"""select * from jobs where (:state is null or state=:state)
        and (:page_cursor is null or id{comparison}:page_cursor)
        order by id {direction} fetch first :page_limit rows only""",
        binds,
    )
    items = [Job.model_validate(r) for r in result[:limit]]
    if supported_kinds is not None:
        for job in items:
            job.waiting_for_worker = job.state == "queued" and job.kind not in supported_kinds
    return Page(items=items, next_cursor=items[-1].id if len(result) > limit else None)


async def claim(
    conn: Connection,
    worker_id: str,
    lease_seconds: int = 60,
    *,
    kinds: Collection[str] | None = None,
) -> Job | None:
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    with conn.cursor() as cursor:
        # No prefetch: SKIP LOCKED locks on fetch, so fetch exactly one row.
        cursor.prefetchrows = 0
        cursor.arraysize = 1
        sql = "select id from jobs where state='queued' and run_after<=systimestamp"
        binds = {}
        if kinds is not None:
            binds = {f"kind_{i}": kind for i, kind in enumerate(sorted(kinds))}
            sql += (
                " and kind in (" + ",".join(":" + name for name in binds) + ")"
                if binds
                else " and 1=0"
            )
        await cursor.execute(
            sql + " order by priority desc,run_after,id for update skip locked", binds
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        job_id = row[0]
        await execute(
            conn,
            """update jobs set state='running',attempts=attempts+1,locked_by=:w,
            lease_until=systimestamp+numtodsinterval(:lease,'SECOND'),
            started_at=coalesce(started_at,systimestamp),finished_at=null where id=:id""",
            {"w": worker_id, "lease": lease_seconds, "id": job_id},
        )
    return await get(conn, job_id)


OWNED = "id=:id and state='running' and locked_by=:w and attempts=:a and lease_until>systimestamp"


def ownership(job: Job) -> dict[str, object]:
    return {"id": job.id, "w": job.locked_by, "a": job.attempts}


async def heartbeat(
    conn: Connection, job: Job, lease_seconds: int = 60, progress: JsonObject | None = None
) -> None:
    fields = "lease_until=systimestamp+numtodsinterval(:lease,'SECOND')"
    binds = {**ownership(job), "lease": lease_seconds}
    if progress is not None:
        fields += ",progress=:progress"
        binds["progress"] = progress
    if not await execute(conn, f"update jobs set {fields} where {OWNED}", binds):
        raise LeaseLost(job.id)


async def complete(conn: Connection, job: Job, result: JsonObject | None = None) -> None:
    if job.kind == "source.ingest":
        await one(conn, "select id from notebook for update")
    if not await execute(
        conn,
        f"""update jobs set state='succeeded',result=:r,finished_at=systimestamp,
        locked_by=null,lease_until=null where {OWNED}""",
        {**ownership(job), "r": result or {}},
    ):
        raise LeaseLost(job.id)
    if job.kind == "source.ingest":
        from glm.store import publish

        await publish.reconcile(conn, job.id)


async def fail(
    conn: Connection, job: Job, error: str, *, backoff_seconds: float | None = None
) -> None:
    if job.kind == "source.ingest":
        await one(conn, "select id from notebook for update")
    retry = job.attempts < job.max_attempts
    delay = backoff_seconds if backoff_seconds is not None else min(3600, 2**job.attempts)
    if not await execute(
        conn,
        f"""update jobs set state=:state,last_error=:error,
        run_after=:after,finished_at=:finished,locked_by=null,lease_until=null where {OWNED}""",
        {
            **ownership(job),
            "state": "queued" if retry else "failed",
            "error": error,
            "after": now() + timedelta(seconds=delay),
            "finished": None if retry else now(),
        },
    ):
        raise LeaseLost(job.id)
    if job.kind == "source.ingest" and not retry:
        from glm.store import publish

        await _settle_ingest(conn, job.id, error[:900])
        await publish.reconcile(conn, job.id)


async def _settle_ingest(conn: Connection, job_id: str, detail: str) -> None:
    from glm.store import sources

    row = await one(
        conn,
        """select s.id from sources s join jobs j on j.id=s.latest_ingest_job
        where j.id=:id and j.state in ('failed','cancelled')
        and s.deleted_at is null and s.status in ('pending','processing')""",
        {"id": job_id},
    )
    if row:
        await sources.set_status(conn, row["id"], "failed", detail)


async def cancel(conn: Connection, job_id: str) -> Job:
    await one(conn, "select id from notebook for update")
    changed = await execute(
        conn,
        """update jobs set state='cancelled',finished_at=systimestamp,
        locked_by=null,lease_until=null where id=:id and state in ('queued','running')""",
        {"id": job_id},
    )
    result = await get(conn, job_id)
    if result is None:
        raise KeyError(job_id)
    if result.kind == "source.ingest":
        from glm.store import publish

        if changed:
            await _settle_ingest(conn, job_id, "Ingestion cancelled / 來源擷取已取消")
        await publish.reconcile(conn, job_id)
    return result


async def release(conn: Connection, job: Job) -> None:
    """Graceful shutdown releases a live attempt without consuming the retry budget."""
    await execute(
        conn,
        f"""update jobs set state='queued',locked_by=null,lease_until=null,
        attempts=attempts-1,run_after=systimestamp where {OWNED}""",
        ownership(job),
    )


async def retry_session_limit(conn: Connection, job: Job, seconds: float = 30) -> None:
    """A database capacity refusal is temporary and does not consume an attempt."""
    if not await execute(
        conn,
        f"""update jobs set state='queued',locked_by=null,lease_until=null,
        attempts=attempts-1,run_after=:after,last_error=:error where {OWNED}""",
        {
            **ownership(job),
            "after": now() + timedelta(seconds=seconds),
            "error": (
                "Database session limit reached; retrying later / 資料庫連線已達上限，稍後重試"
            ),
        },
    ):
        raise LeaseLost(job.id)


async def defer(conn: Connection, job_id: str, seconds: float, reason: str | None = None) -> None:
    """Schedule a queued job to run later without spending an attempt."""
    await execute(
        conn,
        "update jobs set run_after=:after,last_error=:reason where id=:id and state='queued'",
        {"id": job_id, "after": now() + timedelta(seconds=seconds), "reason": reason},
    )


async def requeue_expired(conn: Connection) -> int:
    await one(conn, "select id from notebook for update")
    cutoff = await one(conn, "select systimestamp cutoff from dual")
    assert cutoff is not None
    terminal_ingests = await rows(
        conn,
        """select j.id from jobs j where j.kind='source.ingest' and j.state='running'
        and j.lease_until<=:cutoff and j.attempts>=j.max_attempts
        and exists(select 1 from sources s where s.latest_ingest_job=j.id
          and s.deleted_at is null and s.status in ('pending','processing'))""",
        {"cutoff": cutoff["cutoff"]},
    )
    changed = await execute(
        conn,
        """update jobs set
        state=case when attempts>=max_attempts then 'failed' else 'queued' end,
        finished_at=case when attempts>=max_attempts then systimestamp else null end,
        last_error='Worker lease expired',locked_by=null,lease_until=null,run_after=systimestamp
        where state='running' and lease_until<=:cutoff""",
        {"cutoff": cutoff["cutoff"]},
    )
    if changed:
        from glm.store import publish

        for row in terminal_ingests:
            await _settle_ingest(conn, row["id"], "Worker lease expired / 背景工作租約已到期")
        await publish.reconcile(conn)
    return changed


async def poll_state(conn: Connection, kinds: Collection[str]) -> dict[str, bool]:
    """One read-only idle poll, without a DML/commit or counts over entire tables."""
    from glm.store.vectors import TERMINAL_REEMBED_TARGETS

    row = await one(
        conn,
        f"""select
        case when exists(select 1 from jobs where state='queued' and run_after<=systimestamp
            and kind in (select kind from json_table(:kinds, '$[*]'
                columns(kind varchar2(100) path '$')))) then 1 else 0 end as queued,
        case when exists(select 1 from jobs where state='running' and lease_until<=systimestamp)
            then 1 else 0 end as expired,
        case when exists(select 1 from schedules where enabled=1 and next_run_at<=systimestamp)
            then 1 else 0 end as scheduled,
        case when exists(select 1 {TERMINAL_REEMBED_TARGETS})
            then 1 else 0 end as reembed_cleanup from dual""",
        {"kinds": json.dumps(sorted(kinds))},
    )
    assert row is not None
    return {key: bool(value) for key, value in row.items()}


async def waiting_kinds(conn: Connection, supported: Collection[str]) -> dict[str, int]:
    result = await rows(
        conn,
        """select kind,count(*) n from jobs where state='queued'
        and kind not in (select kind from json_table(:kinds, '$[*]'
            columns(kind varchar2(100) path '$'))) group by kind order by kind""",
        {"kinds": json.dumps(sorted(supported))},
    )
    return {row["kind"]: row["n"] for row in result}
