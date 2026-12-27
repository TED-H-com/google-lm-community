"""Schedule persistence and deterministic next-run calculation (IANA time zones)."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from glm.db.sql import Connection, execute, json_numbers, one, rows
from glm.dto import JsonObject, Schedule, ScheduleSpec, new_id, now, utc


def next_run(spec: ScheduleSpec, after: datetime) -> datetime:
    if (spec.interval_seconds is None) == (spec.daily_at is None):
        raise ValueError("Specify exactly one of interval_seconds or daily_at")
    after = utc(after)
    zone = ZoneInfo(spec.timezone)
    if spec.interval_seconds is not None:
        return after + timedelta(seconds=spec.interval_seconds)
    assert spec.daily_at is not None
    hour, minute = map(int, spec.daily_at.split(":"))
    local = after.astimezone(zone)
    for delta in range(3):
        date = local.date() + timedelta(days=delta)
        candidate = datetime(date.year, date.month, date.day, hour, minute, tzinfo=zone)
        # Spring-forward gaps normalize forward; fall-back chooses the first occurrence.
        candidate = candidate.astimezone(UTC)
        if candidate > after:
            return candidate
    raise ValueError("Unable to compute next daily occurrence")


async def upsert(
    conn: Connection,
    name: str,
    kind: str,
    spec: ScheduleSpec,
    payload: JsonObject | None = None,
    *,
    enabled: bool = True,
    next_run_at: datetime | None = None,
    preserve_due: bool = False,
) -> Schedule:
    existing = None
    if preserve_due and enabled:
        existing = await one(
            conn,
            "select kind,enabled,spec,next_run_at from schedules where name=:name for update",
            {"name": name},
        )
    current = now()
    upcoming = next_run(spec, current)
    if (
        existing
        and existing["enabled"]
        and existing["kind"] == kind
        and ScheduleSpec.model_validate(existing["spec"], extra="ignore") == spec
        and utc(existing["next_run_at"]) <= current
    ):
        next_run_at = utc(existing["next_run_at"])
    await execute(
        conn,
        """merge into schedules t using (select :name name from dual) s
        on (t.name=s.name) when matched then update set kind=:kind,spec=:spec,
        payload=:payload,enabled=:enabled,next_run_at=:next_
        when not matched then insert(id,name,kind,spec,payload,enabled,next_run_at)
        values(:id,:name,:kind,:spec,:payload,:enabled,:next_)""",
        {
            "id": new_id(),
            "name": name,
            "kind": kind,
            "spec": spec.model_dump(exclude_none=True),
            "payload": payload or {},
            "enabled": int(enabled),
            "next_": next_run_at or upcoming,
        },
    )
    row = await one(conn, "select * from schedules where name=:name", {"name": name})
    return Schedule.model_validate(row)


async def list_schedules(conn: Connection) -> list[Schedule]:
    return [
        Schedule.model_validate(r) for r in await rows(conn, "select * from schedules order by id")
    ]


async def list_due(conn: Connection, limit: int = 100) -> list[Schedule]:
    """Lock due rows until the caller commits; independent schedulers skip each other's rows."""
    with conn.cursor() as cursor:
        cursor.prefetchrows = 0
        cursor.arraysize = 1
        await cursor.execute("""select * from schedules
            where enabled=1 and next_run_at<=systimestamp
            order by next_run_at,id for update skip locked""")
        names = [d.name.lower() for d in cursor.description or []]
        return [
            Schedule.model_validate(dict(zip(names, (json_numbers(v) for v in row), strict=True)))
            for row in await cursor.fetchmany(limit)
        ]


async def mark_run(
    conn: Connection, schedule: Schedule, job_id: str, at: datetime | None = None
) -> None:
    at = at or now()
    await execute(
        conn,
        """update schedules set last_run_at=:at,next_run_at=:next_,last_job_id=:job
        where id=:id""",
        {"at": at, "next_": next_run(schedule.spec, at), "job": job_id, "id": schedule.id},
    )
