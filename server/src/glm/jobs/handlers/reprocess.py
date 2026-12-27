"""Resume notebook-wide queueing without holding a notebook transaction across work."""

from glm.api.errors import APIError
from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.ingest import service
from glm.jobs.context import JobContext
from glm.jobs.registry import job_handler
from glm.store import ingestion, jobs, sources


@job_handler("notebook.reprocess")
async def reprocess(ctx: JobContext, payload: JsonObject) -> JsonObject:
    progress = dict(ctx.job.progress)
    cursor = progress.get("cursor")
    queued, skipped = progress.get("queued", 0), progress.get("skipped", 0)
    already_queued = progress.get("already_queued", 0)
    # Bound the sweep at enqueue time; do not chase newly arriving sources forever.
    while True:
        async with ctx.connection() as conn:
            page = await sources.list_sources(conn, limit=100, cursor=cursor)
        items = [
            source
            for source in page.items
            if payload.get("upper_id") and source.id <= payload["upper_id"]
        ]
        for source in items:
            async with ctx.connection() as conn, transaction(conn):
                try:
                    await ingestion.lock_source(conn, source.id)
                    if await ingestion.defer_reprocess(conn, source.id, ctx.job.created_by):
                        already_queued += 1
                    else:
                        await service.reprocess(conn, source.id, ctx.job.created_by)
                        queued += 1
                except (KeyError, APIError) as exc:
                    if isinstance(exc, APIError) and exc.problem.code != "source_raw_missing":
                        raise
                    skipped += 1  # deleted since listing, or no retained original yet
                cursor = source.id
                progress = {
                    "stage": "queue",
                    "fraction": min(
                        0.99, (queued + skipped + already_queued) / max(1, payload.get("total", 0))
                    ),
                    "cursor": cursor,
                    "queued": queued,
                    "skipped": skipped,
                    "already_queued": already_queued,
                }
                # Save the cursor in the same commit as the child job (safe to resume).
                await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds, progress)
        if not page.next_cursor or len(items) != len(page.items):
            break
    await ctx.progress(
        {
            **progress,
            "stage": "queued",
            "fraction": 1.0,
            "queued": queued,
            "skipped": skipped,
            "already_queued": already_queued,
        }
    )
    return {"queued": queued, "skipped": skipped, "already_queued": already_queued}
