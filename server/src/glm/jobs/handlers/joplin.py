from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.jobs.context import JobContext
from glm.jobs.registry import job_handler
from glm.joplin import projection, writeback
from glm.store import joplin as store


@job_handler("joplin.project")
async def project(ctx: JobContext, payload: JsonObject) -> JsonObject:
    total: dict[str, int] = {}
    for _ in range(1000):
        if await ctx.cancelled():
            break
        async with ctx.connection() as conn, transaction(conn):
            result = await projection.batch(conn)
        if not result:
            break
        for key, value in result.items():
            total[key] = total.get(key, 0) + value
        await ctx.progress(total)
    # The scan schedule also drains dirty rows, closing enqueue-vs-running-job races.
    return total


@job_handler("joplin.scan")
async def scan(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn, transaction(conn):
        if await store.pending(conn, 1):
            await store.enqueue_projection(conn)
        candidates = await store.publish_candidates(conn)
    published = 0
    for candidate in candidates:
        if await ctx.cancelled():
            break
        async with ctx.connection() as conn, transaction(conn):
            published += int(await writeback.publish(conn, candidate["id"]))
    async with ctx.connection() as conn, transaction(conn):
        await store.scan_done(conn)
    return {"published": published}


@job_handler("joplin.import")
async def import_jex(ctx: JobContext, payload: JsonObject) -> JsonObject:
    from glm.joplin.archive import import_archive
    from glm.joplin.io import spool
    from glm.store import blobs

    if ctx.job.result and "joplin_import_receipt" in ctx.job.result:
        return ctx.job.result["joplin_import_receipt"]
    with spool() as file:
        async with ctx.connection() as conn:
            async for part in blobs.stream(conn, payload["raw_sha256"]):
                file.write(part)
        file.seek(0)
        result = await import_archive(
            ctx.registry,
            ctx.slug,
            file,
            folders=payload.get("folders"),
            dry_run=payload.get("dry_run", False),
        )
    async with ctx.connection() as conn, transaction(conn):
        await store.finish_import(conn, ctx.job, result)
    return result
