"""Schedule enqueue and advancement share one transaction with row locks and job dedupe."""

from glm.db.sql import Connection
from glm.ingest import service
from glm.store import jobs, schedules


async def tick(conn: Connection) -> int:
    due = await schedules.list_due(conn)
    for schedule in due:
        if schedule.kind == "ingest.maintain":
            job = await service.enqueue_maintain(conn, "system:scheduler", payload=schedule.payload)
        else:
            payload = schedule.payload
            if schedule.kind == "studio.scheduled":
                payload = {**payload, "scheduled_for": schedule.next_run_at.isoformat()}
            job = await jobs.enqueue(
                conn,
                schedule.kind,
                payload,
                dedupe_key=f"schedule:{schedule.id}",
                created_by="system:scheduler",
            )
        await schedules.mark_run(conn, schedule, job.id)
    return len(due)
