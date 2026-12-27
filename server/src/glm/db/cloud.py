"""Single-query wake-up horizon; all durable job/schedule state stays in the notebook."""

from datetime import UTC, datetime

from glm.db.sql import Connection, one


async def next_due(conn: Connection) -> datetime | None:
    row = await one(
        conn,
        """select min(due) due from (
        select min(run_after) due from jobs where state='queued'
        union all select min(lease_until) due from jobs where state='running'
        union all select min(next_run_at) due from schedules where enabled=1
    )""",
    )
    value: datetime | None = row["due"] if row else None
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value
