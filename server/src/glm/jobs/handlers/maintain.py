"""Resumable batch maintenance for non-current passages, expired URL originals and text index."""

from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.ingest.settings import IngestSettings
from glm.jobs.context import JobContext
from glm.jobs.registry import job_handler
from glm.store import ingestion, jobs


@job_handler("ingest.maintain")
async def maintain(ctx: JobContext, payload: JsonObject) -> JsonObject:
    settings = IngestSettings()
    keep_days = int(payload.get("keep_days", settings.keep_superseded_originals_days))
    batch_size = min(200, max(1, int(payload.get("batch_size", 100))))
    progress = dict(ctx.job.progress)
    passages_rows = int(progress.get("passages_rows", 0))
    passages_bytes = int(progress.get("passages_bytes", 0))
    vectors_rows = int(progress.get("vectors_rows", 0))
    vectors_bytes = int(progress.get("vectors_bytes", 0))
    originals_rows = int(progress.get("originals_rows", 0))
    originals_bytes = int(progress.get("originals_bytes", 0))
    versions_released = int(progress.get("versions_released", 0))

    async with ctx.connection() as conn:
        remaining = await ingestion.maintain_totals(conn, keep_days)
    total_passages = max(1, passages_rows + remaining["passages"])
    total_originals = max(1, versions_released + remaining["originals"])

    while True:
        async with ctx.connection() as conn, transaction(conn):
            batch = await ingestion.maintain_passages_batch(conn, limit=batch_size)
            if not batch["passages_rows"]:
                break
            passages_rows += batch["passages_rows"]
            passages_bytes += batch["passages_bytes"]
            vectors_rows += batch["vectors_rows"]
            vectors_bytes += batch["vectors_bytes"]
            progress = {
                "stage": "passages",
                "fraction": min(0.45, 0.45 * passages_rows / total_passages),
                "passages_rows": passages_rows,
                "passages_bytes": passages_bytes,
                "vectors_rows": vectors_rows,
                "vectors_bytes": vectors_bytes,
                "originals_rows": originals_rows,
                "originals_bytes": originals_bytes,
                "versions_released": versions_released,
                "passages": {"rows": passages_rows, "bytes": passages_bytes},
                "vectors": {"rows": vectors_rows, "bytes": vectors_bytes},
                "originals": {"rows": originals_rows, "bytes": originals_bytes},
            }
            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds, progress)

    while True:
        async with ctx.connection() as conn, transaction(conn):
            batch = await ingestion.maintain_originals_batch(conn, keep_days, limit=batch_size)
            if not batch["versions_released"] and not batch.get("requests_released"):
                break
            originals_rows += batch["originals_rows"]
            originals_bytes += batch["originals_bytes"]
            versions_released += batch["versions_released"]
            progress = {
                "stage": "originals",
                "fraction": min(0.9, 0.45 + 0.45 * versions_released / total_originals),
                "passages_rows": passages_rows,
                "passages_bytes": passages_bytes,
                "vectors_rows": vectors_rows,
                "vectors_bytes": vectors_bytes,
                "originals_rows": originals_rows,
                "originals_bytes": originals_bytes,
                "versions_released": versions_released,
                "passages": {"rows": passages_rows, "bytes": passages_bytes},
                "vectors": {"rows": vectors_rows, "bytes": vectors_bytes},
                "originals": {"rows": originals_rows, "bytes": originals_bytes},
            }
            await jobs.heartbeat(conn, ctx.job, ctx.registry.settings.lease_seconds, progress)

    await ctx.progress(
        {
            **progress,
            "stage": "optimize_index",
            "fraction": 0.95,
            "passages": {"rows": passages_rows, "bytes": passages_bytes},
            "vectors": {"rows": vectors_rows, "bytes": vectors_bytes},
            "originals": {"rows": originals_rows, "bytes": originals_bytes},
        }
    )
    # Write-path pruning also leaves pending text-index deletions. An empty pass
    # needs only a single existence query, independent of notebook source count.
    async with ctx.connection() as conn:
        needs_optimization = await ingestion.text_index_needs_optimization(conn)
    if needs_optimization:
        if await ctx.cancelled():
            raise jobs.LeaseLost(ctx.job.id)
        async with ctx.connection() as conn:
            await ingestion.optimize_text_index(conn, maxtime_minutes=1)

    summary: JsonObject = {
        "passages": {"rows": passages_rows, "bytes": passages_bytes},
        "vectors": {"rows": vectors_rows, "bytes": vectors_bytes},
        "originals": {"rows": originals_rows, "bytes": originals_bytes},
        "versions_released": versions_released,
        "index_optimized": needs_optimization,
    }
    await ctx.progress({**progress, **summary, "stage": "ready", "fraction": 1.0})
    return summary
