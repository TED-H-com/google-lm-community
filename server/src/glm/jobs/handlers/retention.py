"""Explicitly scheduled job-history housekeeping in bounded transactions."""

from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.jobs.context import JobContext
from glm.jobs.registry import job_handler
from glm.store import job_retention


@job_handler("jobs.prune")
async def prune(ctx: JobContext, payload: JsonObject) -> JsonObject:
    success_days = payload.get("success_days", 30)
    failed_days = payload.get("failed_days", 90)
    if (
        isinstance(success_days, bool)
        or not isinstance(success_days, int)
        or isinstance(failed_days, bool)
        or not isinstance(failed_days, int)
    ):
        raise ValueError("Job retention days must be integers")
    async with ctx.connection() as conn, transaction(conn):
        return await job_retention.prune(
            conn,
            success_days=success_days,
            failed_days=failed_days,
            apply=True,
        )
