"""Learning repositories. Short transactions serialize on the notebook singleton.

The job lease fences every worker write. Checkpoints and effects commit together;
network/model reservations commit before the corresponding external operation.
"""

import hashlib
from datetime import datetime, timedelta
from typing import Any

from glm.api.errors import APIError
from glm.db.sql import Connection, execute, executemany, one, pagination, rows
from glm.dto import Job, NotebookPatch, ScheduleSpec, new_id, now, utc
from glm.jobs.errors import cached_model_failure
from glm.learn.settings import Policy, RunInput, WatchInput
from glm.store import jobs, notebook, schedules

TABLES = {
    "watches": "learn_watches",
    "inbox": "learn_inbox",
    "gaps": "knowledge_gaps",
    "runs": "learn_runs",
    "quality": "learn_quality",
}
STAGES = (
    "collect",
    "watches",
    "settle",
    "resolve",
    "guides",
    "gaps",
    "overview",
    "quality",
    "housekeeping",
    "digest",
)


def public_row(value: Any) -> Any:
    if isinstance(value, datetime):
        return utc(value)
    if isinstance(value, dict):
        return {k: public_row(v) for k, v in value.items()}
    if isinstance(value, list):
        return [public_row(v) for v in value]
    return value


class BudgetExceeded(Exception):
    def __init__(self, resource: str) -> None:
        self.resource = resource
        super().__init__(f"Daily learning budget reached: {resource}")


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


async def lock(conn: Connection, job: Job | None = None) -> None:
    await one(conn, "select id from notebook for update")
    if job and not await one(
        conn, "select id from jobs where " + jobs.OWNED + " for update", jobs.ownership(job)
    ):
        raise jobs.LeaseLost(job.id)


async def is_scheduled(conn: Connection) -> bool:
    sched = await one(conn, "select enabled from schedules where name='learn.daily'")
    return bool(sched and sched["enabled"])


async def schedule_status(conn: Connection) -> dict[str, Any]:
    state = await one(
        conn, "select failures,paused,last_error from learn_schedule_state where id=1"
    )
    assert state is not None
    return {**state, "paused": bool(state["paused"]), "failure_limit": 3}


async def policy(conn: Connection) -> Policy:
    nb = await notebook.get(conn)
    if nb is None:
        raise KeyError("notebook")
    raw = nb.settings.get("learn")
    sched = await one(conn, "select enabled from schedules where name='learn.daily'")
    active_sched = bool(sched and sched["enabled"])
    if raw is None:
        return Policy(enabled=active_sched)
    val = Policy.model_validate(raw)
    if val.enabled and not active_sched:
        return val.model_copy(update={"enabled": False})
    return val


CADENCE_TOLERANCE = timedelta(minutes=30)


def cadence_tolerance(hours: int) -> timedelta:
    return min(CADENCE_TOLERANCE, timedelta(hours=hours / 48))


def _next_cadence_time(
    current: datetime, prev: datetime | None, hours: int, failures: int, error: str | None
) -> datetime:
    interval_sec = hours * 3600
    if error:
        delay = max(interval_sec, min(86400 * 7, 300 * 2 ** min(failures, 12)))
        return current + timedelta(seconds=delay)
    tolerance_sec = int(cadence_tolerance(hours).total_seconds())
    if prev is not None:
        prev_utc = utc(prev)
        elapsed = (current - prev_utc).total_seconds()
        if elapsed >= -tolerance_sec:
            steps = max(1, int(elapsed // interval_sec) + 1)
            candidate = prev_utc + timedelta(seconds=steps * interval_sec)
            if candidate > current:
                return candidate
    return current + timedelta(seconds=interval_sec)


async def sync_schedule(conn: Connection, value: Policy | None = None) -> None:
    if value is None:
        value = await policy(conn)
    current = now()
    spec = ScheduleSpec(daily_at=value.daily_at, timezone=value.timezone)
    upcoming = schedules.next_run(spec, current)
    subdaily = (
        await one(
            conn,
            """select min(next_check_at) due
            from learn_watches
            where enabled=1
            and json_value(config,'$.interval_hours' returning number)<24""",
        )
        if value.watches
        else None
    )
    if subdaily and subdaily["due"] is not None:
        due = max(current, utc(subdaily["due"]))
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
        budget_stop = await one(
            conn,
            """select id from learn_runs where state='budget' and finished_at>=:midnight
            and json_exists(report, '$.skipped[*]?(@ == "watches")')
            fetch first 1 row only""",
            {"midnight": midnight},
        )
        if budget_stop:
            due = max(due, midnight + timedelta(days=1))
        if due < upcoming:
            upcoming = due
    await schedules.upsert(
        conn,
        "learn.daily",
        "learn.run",
        spec,
        {"scheduled": True},
        enabled=value.enabled,
        next_run_at=upcoming,
        preserve_due=True,
    )


async def configure(conn: Connection, value: Policy) -> Policy:
    await lock(conn)
    await execute(
        conn, "update learn_schedule_state set failures=0,paused=0,last_error=null where id=1"
    )
    await notebook.update(conn, NotebookPatch(settings={"learn": value.model_dump()}))
    await sync_schedule(conn, value)
    return value


async def sync_inbox(conn: Connection) -> None:
    await lock(conn)
    await execute(
        conn,
        """update learn_inbox i set state='new',
        last_error=coalesce(
            (select dbms_lob.substr(j.last_error, 1000, 1) from jobs j where j.id=i.job_id),
            'Acceptance job '
            || coalesce((select j.state from jobs j where j.id=i.job_id), 'missing')
        ),
        updated_at=systimestamp
        where i.state='accepted' and i.source_id is null and i.job_id is not null
        and not exists(
            select 1 from jobs j
            where j.id=i.job_id and j.state in ('queued','running','succeeded')
        )""",
    )
    await execute(
        conn,
        """update learn_inbox i set state='new',source_id=null,
        last_error=coalesce(
            (select dbms_lob.substr(s.status_detail, 1000, 1)
             from sources s where s.id=i.source_id),
            'Source ingestion failed or was cancelled; accept again to retry'
        ),
        updated_at=systimestamp
        where i.state='accepted' and i.source_id is not null
        and exists(
            select 1 from sources s left join jobs j on j.id=s.latest_ingest_job
            where s.id=i.source_id and coalesce(s.current_version,0)=0
            and (s.status='failed' or j.state in ('failed','cancelled'))
        )""",
    )
    # Content identity becomes known only after ingestion has fetched and extracted
    # the source. Reconcile completed intake here, never by extracting in learning.
    duplicates = await rows(
        conn,
        """select i.id,i.source_id,v.content_sha256,
        (select min(o.id) from sources o join source_versions ov
         on ov.source_id=o.id and ov.version=o.current_version
         where o.id<s.id and o.deleted_at is null and o.provenance='original'
         and o.publisher_document_id is null
         and o.status='ready' and ov.content_sha256=v.content_sha256) duplicate_id,
        to_char(sys_extract_utc(s.created_at),'YYYY-MM-DD') day_key
        from learn_inbox i join sources s on s.id=i.source_id
        join source_versions v on v.source_id=s.id and v.version=s.current_version
        where i.state='accepted' and i.content_sha256 is null and s.current_version=1
        and s.created_by='learn' and s.deleted_at is null and s.status='ready'
        and json_value(s.metadata,'$.learn.candidate_id')=i.id""",
    )
    settled = [
        {"id": r["id"], "source": r["duplicate_id"] or r["source_id"], "hash": r["content_sha256"]}
        for r in duplicates
    ]
    await executemany(
        conn,
        "update learn_inbox set source_id=:source,content_sha256=:hash "
        "where id=:id and content_sha256 is null",
        settled,
    )
    duplicates = [r for r in duplicates if r["duplicate_id"]]
    await executemany(
        conn,
        "update sources set deleted_at=systimestamp,enabled=0 where id=:id",
        [{"id": r["source_id"]} for r in duplicates],
    )
    for day in {r["day_key"] for r in duplicates}:
        ledger = await one(
            conn, "select usage from learn_daily where day_key=:day for update", {"day": day}
        )
        if ledger:
            usage = ledger["usage"]
            usage["new_sources"] = max(
                0, usage.get("new_sources", 0) - sum(r["day_key"] == day for r in duplicates)
            )
            await execute(
                conn,
                "update learn_daily set usage=:usage where day_key=:day",
                {"day": day, "usage": usage},
            )


async def listing(
    conn: Connection,
    kind: str,
    state: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    if kind == "inbox":
        await sync_inbox(conn)
    table = TABLES[kind]
    binds = pagination(limit, cursor)
    where = "where (:page_cursor is null or id<:page_cursor)"
    if state is not None and kind in {"inbox", "gaps", "runs"}:
        where += " and state=:state"
        binds["state"] = state
    result = await rows(
        conn,
        f"select * from {table} {where} order by id desc fetch first :page_limit rows only",
        binds,
    )
    # Embeddings are an implementation detail, not a JSON response.
    for item in result:
        item.pop("embedding", None)
    return {
        "items": public_row(result[:limit]),
        "next_cursor": result[limit - 1]["id"] if len(result) > limit else None,
    }


async def get(conn: Connection, kind: str, item_id: str) -> dict[str, Any]:
    result = await one(conn, f"select * from {TABLES[kind]} where id=:id", {"id": item_id})
    if result is None:
        raise KeyError(item_id)
    result.pop("embedding", None)
    return public_row(result)


async def add_watch(conn: Connection, value: WatchInput) -> dict[str, Any]:
    await lock(conn)
    watch_id = new_id()
    await execute(
        conn,
        """insert into learn_watches(id,kind,config,enabled,next_check_at)
        values(:id,:kind,:config,:enabled,:now)""",
        {
            "id": watch_id,
            "kind": value.kind,
            "config": value.model_dump(),
            "enabled": int(value.enabled),
            "now": now(),
        },
    )
    await sync_schedule(conn)
    return await get(conn, "watches", watch_id)


async def update_watch(conn: Connection, watch_id: str, value: WatchInput) -> dict[str, Any]:
    await lock(conn)
    await get(conn, "watches", watch_id)
    await execute(
        conn,
        """update learn_watches set kind=:kind,config=:config,enabled=:enabled,
        next_check_at=:now where id=:id""",
        {
            "id": watch_id,
            "kind": value.kind,
            "config": value.model_dump(),
            "enabled": int(value.enabled),
            "now": now(),
        },
    )
    await sync_schedule(conn)
    return await get(conn, "watches", watch_id)


async def remove_watch(conn: Connection, watch_id: str) -> None:
    await lock(conn)
    await get(conn, "watches", watch_id)
    await execute(conn, "delete from learn_watches where id=:id", {"id": watch_id})
    await sync_schedule(conn)


async def has_sources_watch(conn: Connection) -> bool:
    row = await one(
        conn,
        "select id from learn_watches where kind='sources' fetch first 1 row only",
    )
    return row is not None


async def due_watches(conn: Connection, limit: int, watch_id: str | None) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select * from learn_watches where
        (:id is not null and id=:id) or (:id is null and enabled=1 and next_check_at<=
        :now+numtodsinterval(least(1800,
        json_value(config,'$.interval_hours' returning number)*75),'SECOND'))
        order by next_check_at,id fetch first :n rows only""",
        {"id": watch_id, "now": now(), "n": limit},
    )


async def save_watch_cursor(conn: Connection, watch_id: str, cursor_state: dict[str, Any]) -> None:
    await execute(
        conn,
        "update learn_watches set cursor_state=:cursor where id=:id",
        {"id": watch_id, "cursor": cursor_state},
    )


async def checked_watch(conn: Connection, watch: dict[str, Any], error: str | None = None) -> None:
    current = now()
    failures = watch["failures"] + 1 if error else 0
    hours = int(watch["config"]["interval_hours"])
    next_at = _next_cadence_time(current, watch.get("next_check_at"), hours, failures, error)
    await execute(
        conn,
        """update learn_watches set last_checked_at=:now,
        next_check_at=:next_,last_error=:error,failures=:failures where id=:id""",
        {
            "id": watch["id"],
            "now": current,
            "next_": next_at,
            "error": error[:1000] if error else None,
            "failures": failures,
        },
    )
    await sync_schedule(conn)


async def checkpoint(conn: Connection, owner: str, key: str) -> dict[str, Any] | None:
    row = await one(
        conn,
        "select result from learn_checkpoints where owner_id=:id and operation_key=:key",
        {"id": owner, "key": key},
    )
    return row["result"] if row else None


async def save_checkpoint(conn: Connection, owner: str, key: str, result: dict[str, Any]) -> None:
    await execute(
        conn,
        """merge into learn_checkpoints t using (select :id id,:key k from dual) s
        on(t.owner_id=s.id and t.operation_key=s.k)
        when matched then update set result=:result,updated_at=systimestamp
        when not matched then insert(owner_id,operation_key,result) values(:id,:key,:result)""",
        {"id": owner, "key": key, "result": result},
    )


async def model_failure(conn: Connection, key: str, input_hash: str) -> dict[str, Any] | None:
    row = await one(
        conn,
        """select result from learn_checkpoints
        where owner_id='model_failures' and operation_key=:key
        and updated_at > systimestamp - interval '1' day""",
        {"key": key},
    )
    if row and row["result"].get("input_hash") == input_hash:
        return row["result"]
    return None


async def save_model_failure(conn: Connection, key: str, result: dict[str, Any]) -> None:
    await save_checkpoint(conn, "model_failures", key, result)


async def checked_source_refresh(
    conn: Connection, source_id: str, interval_hours: int, error: str | None = None
) -> None:
    row = await one(
        conn,
        "select metadata,last_checked_at from sources "
        "where id=:id and publisher_document_id is null",
        {"id": source_id},
    )
    if row is None:
        return
    current = now()
    meta = dict(row["metadata"] or {})
    learn_meta = dict(meta.get("learn") or {})
    failures = int(learn_meta.get("failures", 0)) + 1 if error else 0
    prev: datetime | None = row.get("last_checked_at")
    if learn_meta.get("next_check_at"):
        try:
            prev = utc(datetime.fromisoformat(learn_meta["next_check_at"]))
        except ValueError:
            pass
    next_at = _next_cadence_time(current, prev, interval_hours, failures, error)
    learn_meta["failures"] = failures
    learn_meta["last_error"] = error[:1000] if error else None
    learn_meta["checked_at"] = current.isoformat()
    learn_meta["next_check_at"] = next_at.isoformat()
    learn_meta["interval_hours"] = interval_hours
    meta["learn"] = learn_meta
    await execute(
        conn,
        """update sources set last_checked_at=:now,status_detail=:detail,
        metadata=:meta,updated_at=:now where id=:id and publisher_document_id is null""",
        {"id": source_id, "now": current, "detail": error[:1000] if error else None, "meta": meta},
    )


async def gap_error(conn: Connection, gap_id: str, error: str | None) -> None:
    await execute(
        conn,
        "update knowledge_gaps set last_error=:error where id=:id",
        {"id": gap_id, "error": error[:1000] if error else None},
    )


async def reserve(conn: Connection, value: Policy, amounts: dict[str, int]) -> str:
    """Conservative UTC-day ledger. Unknown/failed calls retain their reservation."""
    await lock(conn)
    day = now().date().isoformat()
    row = await one(conn, "select usage from learn_daily where day_key=:day", {"day": day})
    usage = row["usage"] if row else {}
    # An owner may lower a limit while a run is in progress. Never let a saved
    # run policy bypass that new limit, or increase the original run's allowance.
    current_limits = (await policy(conn)).limits()
    if amounts.get("bytes", 0):
        allocated = await one(conn, "select coalesce(sum(bytes),0) n from user_segments")
        # Keep room for indexes, vectors and the small budget-stop digest.
        if allocated and allocated["n"] + amounts["bytes"] * 4 > 20 * 1024**3 - 64 * 1024**2:
            raise BudgetExceeded("storage")
    for key, amount in amounts.items():
        if amount < 0:
            raise ValueError("Reservation cannot be negative")
        limit = value.limits().get(key)
        if limit is not None:
            limit = min(limit, current_limits[key])
        if limit is not None and usage.get(key, 0) + amount > limit:
            raise BudgetExceeded(key)
    usage = {**usage, **{k: usage.get(k, 0) + n for k, n in amounts.items()}}
    await execute(
        conn,
        """merge into learn_daily t using(select :day d from dual) s on(t.day_key=s.d)
        when matched then update set usage=:usage
        when not matched then insert(day_key,usage) values(:day,:usage)""",
        {"day": day, "usage": usage},
    )
    return day


async def refund_bytes(conn: Connection, day: str, amount: int) -> None:
    await lock(conn)
    row = await one(conn, "select usage from learn_daily where day_key=:day", {"day": day})
    if row:
        usage = row["usage"]
        usage["bytes"] = max(0, usage.get("bytes", 0) - max(0, amount))
        await execute(
            conn,
            "update learn_daily set usage=:usage where day_key=:day",
            {"day": day, "usage": usage},
        )


async def refund_tokens(conn: Connection, day: str, amount: int) -> None:
    await lock(conn)
    row = await one(conn, "select usage from learn_daily where day_key=:day", {"day": day})
    if row:
        usage = row["usage"]
        usage["model_tokens"] = max(0, usage.get("model_tokens", 0) - amount)
        await execute(
            conn,
            "update learn_daily set usage=:usage where day_key=:day",
            {"day": day, "usage": usage},
        )


async def usage(conn: Connection) -> dict[str, Any]:
    row = await one(
        conn, "select usage from learn_daily where day_key=:day", {"day": now().date().isoformat()}
    )
    return row["usage"] if row else {}


async def request_run(conn: Connection, options: RunInput, actor: str | None = None) -> Job:
    await lock(conn)
    if options.watch_id:
        await get(conn, "watches", options.watch_id)
    return await jobs.enqueue(
        conn, "learn.run", options.model_dump(), dedupe_key="learn.run", created_by=actor
    )


async def start_run(conn: Connection, job: Job) -> dict[str, Any] | None:
    await lock(conn, job)
    existing = await one(conn, "select * from learn_runs where request_job_id=:id", {"id": job.id})
    if existing:
        return existing
    active = await one(conn, "select * from learn_runs where state='running'")
    if active:
        current_job = await one(
            conn,
            """select state from jobs where kind='learn.step'
            and json_value(payload,'$.run_id')=:id
            and json_value(payload,'$.stage' returning number)=:stage
            order by id desc fetch first 1 row only""",
            {"id": active["id"], "stage": active["stage"]},
        )
        if current_job and current_job["state"] in {"failed", "cancelled"}:
            await fail_run(conn, active["id"], "Stage job " + current_job["state"])
        else:
            return None
    value = await policy(conn)
    if job.payload.get("scheduled") and not value.enabled:
        return None
    options = RunInput.model_validate(job.payload, extra="ignore")
    run_id = new_id()
    await execute(
        conn,
        """insert into learn_runs(id,request_job_id,state,policy,options)
        values(:id,:job,:state,:policy,:options)""",
        {
            "id": run_id,
            "job": job.id,
            "state": "dry_run" if options.dry_run else "running",
            "policy": value.model_dump(),
            "options": options.model_dump(),
        },
    )
    if options.dry_run:
        plan = {
            "stages": list(STAGES),
            "limits": value.limits(),
            "usage": await usage(conn),
            "due_watches": len(await due_watches(conn, value.max_items, options.watch_id)),
        }
        await execute(
            conn,
            "update learn_runs set report=:report,finished_at=systimestamp where id=:id",
            {"report": plan, "id": run_id},
        )
    else:
        await enqueue_stage(conn, run_id, 0)
    return await get(conn, "runs", run_id)


async def enqueue_stage(
    conn: Connection, run_id: str, stage: int, *, delay: int = 0, poll: int = 0
) -> Job:
    return await jobs.enqueue(
        conn,
        "learn.step",
        {"run_id": run_id, "stage": stage, "poll": poll},
        dedupe_key=f"learn.step:{run_id}:{stage}:{poll}",
        run_after=now() + timedelta(seconds=delay) if delay else None,
    )


async def advance(conn: Connection, run: dict[str, Any], report: dict[str, Any]) -> None:
    stage = run["stage"] + 1
    await execute(
        conn,
        "update learn_runs set stage=:stage,report=:report where id=:id",
        {"stage": stage, "report": report, "id": run["id"]},
    )
    if stage < len(STAGES):
        await enqueue_stage(conn, run["id"], stage)
    else:
        await execute(
            conn,
            """update learn_runs set state=:state,finished_at=:now
            where id=:id""",
            {
                "state": "budget" if report.get("budget") else "completed",
                "now": now(),
                "id": run["id"],
            },
        )
        await sync_schedule(conn)
        await execute(
            conn,
            "update learn_schedule_state set failures=0,last_error=null where id=1 and paused=0",
        )


async def set_report(conn: Connection, run_id: str, report: dict[str, Any]) -> None:
    await execute(
        conn, "update learn_runs set report=:report where id=:id", {"id": run_id, "report": report}
    )


async def fail_run(conn: Connection, run_id: str, error: str) -> None:
    await lock(conn)
    run = await get(conn, "runs", run_id)
    if run["state"] != "running":
        return
    await execute(
        conn,
        "update learn_runs set state='failed',report=:report,finished_at=systimestamp where id=:id",
        {"id": run_id, "report": {**run["report"], "fatal_error": error}},
    )
    await execute(
        conn,
        "update learn_schedule_state set failures=failures+1,"
        "paused=case when failures+1>=3 then 1 else paused end,last_error=:error where id=1",
        {"error": error[:1000]},
    )
    await execute(
        conn,
        "update schedules set enabled=0 where name='learn.daily' "
        "and exists(select 1 from learn_schedule_state where paused=1)",
    )
    if await is_scheduled(conn):
        await sync_schedule(conn)


async def candidate(
    conn: Connection,
    *,
    url: str,
    title: str,
    snippet: str,
    origin: str,
    reason: str,
    relevance: float,
    watch_id: str | None = None,
    gap_id: str | None = None,
    entry_id: str | None = None,
) -> dict[str, Any] | None:
    await lock(conn)
    found = await one(
        conn, "select id from learn_inbox where url_hash=:hash", {"hash": url_hash(url)}
    )
    if found:
        return None  # Rejected and expired URLs remain remembered.
    if watch_id and entry_id:
        found_entry = await one(
            conn,
            "select id from learn_inbox where watch_id=:watch and entry_id=:entry_id",
            {"watch": watch_id, "entry_id": entry_id[:1000]},
        )
        if found_entry:
            return None
    if await one(
        conn,
        "select id from sources where origin_uri=:url and deleted_at is null "
        "and provenance='original' and publisher_document_id is null",
        {"url": url},
    ):
        return None
    item_id = new_id()
    await execute(
        conn,
        """insert into learn_inbox
        (id,url,url_hash,entry_id,title,snippet,origin,reason,relevance,watch_id,gap_id)
        values(:id,:url,:hash,:entry_id,:title,:snippet,:origin,:reason,:score,:watch,:gap)""",
        {
            "id": item_id,
            "url": url,
            "hash": url_hash(url),
            "entry_id": entry_id[:1000] if entry_id else None,
            "title": title[:1000],
            "snippet": snippet[:8000],
            "origin": origin,
            "reason": reason[:1000],
            "score": relevance,
            "watch": watch_id,
            "gap": gap_id,
        },
    )
    return await get(conn, "inbox", item_id)


async def accept(
    conn: Connection, item_id: str, *, automatic: bool = False, run_id: str | None = None
) -> dict[str, Any]:
    await lock(conn)
    await sync_inbox(conn)
    item = await get(conn, "inbox", item_id)
    if item["state"] == "accepted":
        return item
    if item["state"] != "new":
        raise APIError(409, "inbox_not_new", "Only new candidates can be accepted")
    if automatic:
        watch = await get(conn, "watches", item["watch_id"])
        config = watch["config"]
        key = f"watch:{watch['id']}"
        used = await usage(conn)
        if (
            not config["auto_accept"]
            or item["relevance"] < config["relevance_threshold"]
            or used.get(key, 0) >= config["daily_cap"]
        ):
            return item
        await reserve(conn, await policy(conn), {key: 1})
    job = await jobs.enqueue(
        conn,
        "learn.accept",
        {"candidate_id": item_id, "run_id": run_id},
        dedupe_key=f"learn.accept:{item_id}",
    )
    await execute(
        conn,
        """update learn_inbox set state='accepted',job_id=:job,last_error=null,
        updated_at=systimestamp where id=:id""",
        {"id": item_id, "job": job.id},
    )
    return await get(conn, "inbox", item_id)


async def reject(conn: Connection, item_id: str) -> dict[str, Any]:
    await lock(conn)
    await sync_inbox(conn)
    item = await get(conn, "inbox", item_id)
    if item["state"] == "accepted":
        raise APIError(409, "inbox_accepted", "An accepted candidate cannot be rejected")
    await execute(
        conn,
        "update learn_inbox set state='rejected',updated_at=systimestamp where id=:id",
        {"id": item_id},
    )
    return await get(conn, "inbox", item_id)


async def accepted_source(
    conn: Connection, item_id: str, source_id: str, content_hash: str | None
) -> None:
    await execute(
        conn,
        """update learn_inbox set source_id=:source,content_sha256=:hash,
        last_error=null,updated_at=systimestamp where id=:id""",
        {"id": item_id, "source": source_id, "hash": content_hash},
    )


async def accept_failed(conn: Connection, item_id: str, error: str) -> None:
    await execute(
        conn,
        """update learn_inbox set state='new',last_error=:error,updated_at=systimestamp
        where id=:id and source_id is null""",
        {"id": item_id, "error": error[:1000]},
    )


async def gap_state(
    conn: Connection, item_id: str, state: str, source_id: str | None = None
) -> dict[str, Any]:
    if state not in {
        "open",
        "searching",
        "candidates",
        "source_added",
        "answered",
        "resolved",
        "dismissed",
    }:
        raise ValueError("Invalid gap state")
    await execute(
        conn,
        """update knowledge_gaps set state=:state,resolved_source_id=:source,
        search_attempts=case when :state='open' then 0 else search_attempts end,
        searched_at=case when :state='open' then null else searched_at end,
        last_error=case when :state='open' then null else last_error end,
        source_added_at=case when :state='open' then null else source_added_at end
        where id=:id""",
        {"id": item_id, "state": state, "source": source_id},
    )
    return await get(conn, "gaps", item_id)


async def pending(conn: Connection, run_id: str) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select id,kind,state from jobs where state in ('queued','running')
        and (kind='source.ingest' or (kind='learn.accept' and json_value(payload,'$.run_id')=:id))
        order by id fetch first 200 rows only""",
        {"id": run_id},
    )


async def refresh_failures(conn: Connection, run_id: str) -> list[str]:
    failed = await rows(
        conn,
        """select j.id,j.last_error,s.id source_id,s.metadata
        from learn_checkpoints c join jobs j on j.id=json_value(c.result,'$.job_id')
        join sources s on s.id=json_value(c.result,'$.source_id')
        where c.owner_id=:id and c.operation_key like 'refresh:%'
        and j.state in ('failed','cancelled')""",
        {"id": run_id},
    )
    errors = []
    for item in failed:
        key = "ingestion:error:" + item["id"]
        error = f"source {item['source_id']}: {item['last_error'] or 'Ingestion cancelled'}"
        if not await checkpoint(conn, run_id, key):
            hours = (item["metadata"].get("learn") or {}).get("interval_hours", 24)
            await checked_source_refresh(conn, item["source_id"], hours, error)
            await save_checkpoint(conn, run_id, key, {"error": error})
        errors.append(error)
    return errors


async def http_info(conn: Connection, url: str) -> dict[str, Any] | None:
    return await one(conn, "select * from learn_http where url_hash=:hash", {"hash": url_hash(url)})


async def save_http(conn: Connection, url: str, result: dict[str, Any]) -> None:
    await execute(
        conn,
        """merge into learn_http t using(select :hash h from dual) s on(t.url_hash=s.h)
        when matched then update set etag=:etag,last_modified=:modified,raw_sha256=:raw_hash,
        media_type=:media,final_url=:url,checked_at=systimestamp
        when not matched then insert(url_hash,etag,last_modified,raw_sha256,media_type,final_url)
        values(:hash,:etag,:modified,:raw_hash,:media,:url)""",
        {
            "hash": url_hash(url),
            "etag": result.get("etag"),
            "modified": result.get("last_modified"),
            "raw_hash": result.get("raw_sha256"),
            "media": result.get("media_type"),
            "url": result["final_url"],
        },
    )


async def set_digest(conn: Connection, run_id: str, source_id: str) -> None:
    await execute(
        conn,
        "update learn_runs set digest_source_id=:source where id=:id",
        {"id": run_id, "source": source_id},
    )


async def checkpoint_results(conn: Connection, owner: str, prefix: str) -> list[dict[str, Any]]:
    result = await rows(
        conn,
        """select result from learn_checkpoints where owner_id=:id
        and (:prefix is null or substr(operation_key,1,length(:prefix))=:prefix)
        order by operation_key""",
        {"id": owner, "prefix": prefix},
    )
    return [row["result"] for row in result]


async def checkpoint_errors(conn: Connection, owner: str) -> list[str]:
    """Resume even if a budget stop prevented the previous stage returning its errors."""
    checkpoints = await rows(
        conn,
        "select operation_key,result from learn_checkpoints "
        "where owner_id=:id order by operation_key",
        {"id": owner},
    )
    errors = []
    for row in checkpoints:
        result = row["result"]
        if row["operation_key"].startswith("model:"):
            # A successful reply may itself contain an arbitrary "error" field.
            if result.get("failed"):
                errors.append(cached_model_failure(result.get("error")))
        elif result.get("error"):
            errors.append(str(result["error"]))
    return errors
