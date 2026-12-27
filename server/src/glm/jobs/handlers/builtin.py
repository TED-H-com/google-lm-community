"""Small operational handlers; later features add modules alongside this one."""

from glm.db.lifecycle import keepalive
from glm.dto import JsonObject
from glm.jobs.context import JobContext
from glm.jobs.registry import job_handler


@job_handler("noop")
async def noop(ctx: JobContext, payload: JsonObject) -> JsonObject:
    await ctx.progress({"completed": 1, "total": 1})
    return {"echo": payload}


@job_handler("keepalive")
async def keepalive_handler(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn:
        await keepalive(conn)
    return {"alive": True}
