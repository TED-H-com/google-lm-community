"""Auto-discovered generation and schedule dispatch."""

from contextlib import suppress
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from glm.db.sql import execute, transaction
from glm.dto import JsonObject, now
from glm.jobs.context import JobContext
from glm.jobs.errors import JobInputError, public_failure
from glm.jobs.registry import job_handler
from glm.store import jobs, studio
from glm.studio.service import Generation
from glm.studio.types import Create


@job_handler("studio.generate")
async def generate(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn:
        artifact = await studio.get(conn, payload["artifact_id"])
        steps = await studio.checkpoints(conn, artifact["id"])
    if artifact["state"] == "ready":
        return {"artifact_id": artifact["id"]}
    try:
        return await Generation(ctx, artifact, steps).run()
    except jobs.LeaseLost:
        raise
    except Exception as exc:
        if isinstance(exc, (ValueError, KeyError)) or getattr(exc, "retryable", True) is False:
            ctx.job.max_attempts = ctx.job.attempts
        sched_name = (artifact.get("parameters") or {}).get("schedule_name")
        if ctx.job.attempts >= ctx.job.max_attempts:
            candidate_blobs: list[str] = []
            async with ctx.connection() as conn, transaction(conn):
                # A late error must not overwrite a cancellation or a newer attempt.
                await studio.fence(conn, ctx.job, artifact["id"])
                await execute(
                    conn,
                    """update artifacts set state='failed',updated_at=systimestamp
                    where id=:id and state<>'ready'""",
                    {"id": artifact["id"]},
                )
                if sched_name:
                    await studio.schedule_record_outcome(
                        conn,
                        sched_name,
                        succeeded=False,
                        error=public_failure(exc),
                        outcome_key=f"artifact:{artifact['id']}",
                    )
                    candidate_blobs = await studio.enforce_schedule_retention(conn, sched_name)
            if candidate_blobs:
                with suppress(Exception):
                    for idx in range(0, len(candidate_blobs), 10):
                        batch = candidate_blobs[idx : idx + 10]
                        async with ctx.connection() as conn, transaction(conn):
                            await studio._purge_unreferenced_blobs(conn, batch)
        raise


@job_handler("studio.scheduled")
async def scheduled(ctx: JobContext, payload: JsonObject) -> JsonObject:
    sched_name = str(payload.get("name") or "")
    try:
        async with ctx.connection() as conn, transaction(conn):
            await studio.reconcile_schedules(conn)
            sched_row = await studio._find_schedule(conn, sched_name) if sched_name else None
            if sched_row is not None and not sched_row["enabled"]:
                return {"skipped": "paused"}
        weekday = payload.get("weekday")
        if weekday is not None:
            scheduled_for = payload.get("scheduled_for")
            occurrence = (
                datetime.fromisoformat(str(scheduled_for))
                if scheduled_for is not None
                else ctx.job.created_at
            )
            if occurrence.utcoffset() is None:
                raise JobInputError("Scheduled occurrence must include a time zone")
            if occurrence.astimezone(ZoneInfo(payload["timezone"])).weekday() != weekday:
                return {"skipped": "weekday"}
        body = Create.model_validate(payload["request"], extra="ignore")
        body.parameters.notify = True
        body.parameters.schedule_name = studio._strip_studio_prefix(sched_name)
        async with ctx.connection() as conn, transaction(conn):
            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds)
            if payload.get("changed_only"):
                body.parameters.changed_since = await studio.last_scheduled(
                    conn, body.parameters.schedule_name
                ) or now() - timedelta(days=7)
                if not await studio.evidence(
                    conn, body.parameters, include_empty=body.kind == "extraction"
                ):
                    return {"skipped": "no_changes"}
            artifact = await studio.create(
                conn, body, "system:studio-schedule", origin_key=ctx.job.id
            )
        return {"artifact_id": artifact["id"], "job_id": artifact["job_id"]}
    except jobs.LeaseLost:
        raise
    except Exception as exc:
        if isinstance(exc, (ValueError, KeyError)):
            ctx.job.max_attempts = ctx.job.attempts
        if sched_name and ctx.job.attempts >= ctx.job.max_attempts:
            async with ctx.connection() as conn, transaction(conn):
                await studio.schedule_record_outcome(
                    conn,
                    sched_name,
                    succeeded=False,
                    error=public_failure(exc),
                    outcome_key=f"dispatch:{ctx.job.id}",
                )
        raise
