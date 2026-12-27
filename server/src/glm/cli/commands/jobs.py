"""Inspect durable job progress, including notebook reprocess and its source jobs."""

from typing import Any

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.dto import JobState
from glm.store import jobs as store

app = typer.Typer(
    help="Read notebook jobs and their progress.",
    context_settings={"allow_interspersed_args": True},
)


@app.callback(invoke_without_command=True)
def listing(
    slug: str,
    state: JobState | None = None,
    limit: int = 50,
    cursor: str | None = None,
    job_id: str | None = None,
    newest: bool = typer.Option(True, "--newest/--oldest", help="Newest jobs first / 最新工作優先"),
) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn:
            if job_id:
                job = await store.get(conn, job_id)
                if job is None:
                    raise KeyError(job_id)
                return job
            return await store.list_jobs(
                conn, state=state, limit=limit, cursor=cursor, newest_first=newest
            )

    run(operation)
