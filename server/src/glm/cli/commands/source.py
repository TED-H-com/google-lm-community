"""Source operations use the same queue seam as HTTP and gateways."""

import asyncio
import mimetypes
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from glm.answer.settings import AnswerSettings
from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import Job, SourceCreate, SourceFilters
from glm.ingest import service
from glm.store import ingestion, jobs, sources

app = typer.Typer(help="Add, inspect, edit and remove notebook sources.")


class JobError(RuntimeError):
    def __init__(self, job: Job) -> None:
        self.job = job
        result = job.result if isinstance(job.result, dict) else {}
        progress = job.progress if isinstance(job.progress, dict) else {}
        self.code = str(
            result.get("code")
            or result.get("failure_code")
            or progress.get("code")
            or progress.get("failure_code")
            or f"job_{job.state}"
        )
        self.detail = str(
            job.last_error
            or result.get("detail")
            or result.get("error")
            or f"Job {job.id} ({job.kind}) {job.state}"
        )
        super().__init__(f"{self.code} ({job.kind} {job.id}, state={job.state}): {self.detail}")


async def wait_job(reg: DatabaseRegistry, slug: str, job: Job) -> Job:
    async with asyncio.timeout(3600):
        while job.state in {"queued", "running"}:
            await asyncio.sleep(0.25)
            async with reg.connection(slug) as conn:
                current = await jobs.get(conn, job.id)
                if current is None:
                    raise KeyError(job.id)
                job = current
    if job.state != "succeeded":
        raise JobError(job)
    return job


def expand_paths(paths: list[str]) -> list[str]:
    expanded = []
    for value in paths:
        path = Path(value)
        if not value.startswith(("http://", "https://")) and path.is_dir():
            expanded.extend(
                str(p) for p in sorted(path.rglob("*")) if p.is_file() and not p.is_symlink()
            )
        else:
            expanded.append(value)
    return expanded


@app.command()
def add(
    slug: str,
    paths: Annotated[list[str], typer.Argument()],
    title: Annotated[str | None, typer.Option()] = None,
    kind: Annotated[str, typer.Option()] = "file",
    wait: Annotated[bool, typer.Option("--wait")] = False,
) -> None:
    if kind not in {"file", "text", "note"}:
        raise typer.BadParameter("kind must be file, text or note")

    async def operation(reg: DatabaseRegistry) -> list[dict[str, Any]]:
        results = []
        expanded = await asyncio.to_thread(expand_paths, paths)
        for value in expanded:
            if value.startswith(("http://", "https://")):
                async with reg.connection(slug) as conn, transaction(conn):
                    result = await service.create(
                        conn,
                        SourceCreate(
                            kind="url",
                            title=title,
                            origin_uri=value,
                            metadata={"title_origin": "given"} if title and title.strip() else {},
                            created_by="user:cli",
                        ),
                    )
            else:
                path = Path(value)
                media = (
                    "text/markdown"
                    if kind in {"note", "text"}
                    else mimetypes.guess_type(path.name)[0]
                )
                async with (
                    service.stage_path(path) as staged,
                    reg.connection(slug) as conn,
                    transaction(conn),
                ):
                    result = await service.create(
                        conn,
                        SourceCreate(
                            kind=kind,
                            title=title,
                            media_type=media,
                            metadata={
                                "filename": path.name,
                                **({"title_origin": "given"} if title and title.strip() else {}),
                            },
                            created_by="user:cli",
                        ),
                        staged,
                    )
            if wait and result["job"]:
                result["job"] = await wait_job(reg, slug, result["job"])
                async with reg.connection(slug) as conn:
                    result["source"] = await ingestion.detail(conn, result["source"]["id"])
            results.append(result)
        return results

    run(operation)


@app.command("list")
def listing(slug: str, limit: int = 50, cursor: str | None = None) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn:
            return await ingestion.listing(conn, SourceFilters(), None, limit, cursor)

    run(operation)


@app.command()
def show(slug: str, source_id: str) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn:
            return await ingestion.detail(conn, source_id)

    run(operation)


def _interactive() -> bool:
    return sys.stdin.isatty()


def _source_title(slug: str, source_id: str) -> str:
    async def lookup() -> str:
        reg = DatabaseRegistry()
        try:
            async with reg.connection(slug) as conn:
                source = await sources.get(conn, source_id, include_deleted=True)
            if source is None:
                raise KeyError(source_id)
            return source.title or source_id
        finally:
            await reg.close()

    try:
        return asyncio.run(lookup())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _confirm_purge(slug: str, source_id: str) -> None:
    shown = " ".join(_source_title(slug, source_id).split()) or source_id
    prompt = (
        f'Permanently delete source "{shown}" ({source_id})? This cannot be undone. '
        f"永久刪除來源「{shown}」（{source_id}）？此動作無法復原。"
    )
    if not _interactive():
        typer.echo(
            f"{prompt} Pass --yes to confirm in a script. 腳本請加上 --yes 以確認。",
            err=True,
        )
        raise typer.Exit(1)
    typer.confirm(prompt, abort=True)


@app.command()
def rm(
    slug: str,
    source_id: str,
    purge: Annotated[bool, typer.Option()] = False,
    yes: Annotated[bool, typer.Option("--yes")] = False,
) -> None:
    if purge and not yes:
        _confirm_purge(slug, source_id)

    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            await ingestion.delete(conn, source_id, purge, actor="user:cli")
        return {"deleted": source_id, "purged": purge}

    run(operation)


@app.command()
def refresh(
    slug: str, source_id: str, wait: Annotated[bool, typer.Option("--wait")] = False
) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            job = await service.refresh(conn, source_id, "user:cli")
        return await wait_job(reg, slug, job) if wait else job

    run(operation)


@app.command()
def text(
    slug: str,
    source_id: str,
    text: Annotated[str | None, typer.Option("--text")] = None,
    wait: Annotated[bool, typer.Option("--wait")] = False,
) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            if text is None:
                value = await ingestion.version(conn, source_id)
                return {
                    "source_id": source_id,
                    "version": value["version"],
                    "text": value["text_content"],
                }
            result = await service.edit(conn, source_id, text, None, "user:cli")
        if wait:
            result["job"] = await wait_job(reg, slug, result["job"])
        return result

    run(operation)


@app.command()
def reprocess(
    slug: str,
    source_id: Annotated[str | None, typer.Argument()] = None,
    all_sources: Annotated[bool, typer.Option("--all")] = False,
    wait: Annotated[
        bool, typer.Option("--wait", help="Wait for this job; --all waits for queueing.")
    ] = False,
) -> None:
    if bool(source_id) == all_sources:
        raise typer.BadParameter("Provide a source ID or --all")

    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            job = (
                await service.reprocess_all(conn, "user:cli")
                if all_sources
                else await service.reprocess(conn, source_id or "", "user:cli")
            )
        if not wait:
            return job
        # A pending fetch can defer the requested work to a retained-byte rebuild.
        # Both jobs share the command's original one-hour waiting budget.
        async with asyncio.timeout(3600):
            completed = await wait_job(reg, slug, job)
            child_id = (completed.result or {}).get("reprocess_job_id")
            if source_id and child_id:
                async with reg.connection(slug) as conn:
                    child = await jobs.get(conn, child_id)
                if child is None:
                    raise KeyError(child_id)
                return await wait_job(reg, slug, child)
            return completed

    run(operation)


@app.command("refresh-language")
def refresh_language(slug: str, source_id: str) -> None:
    """Preview: off by default. Set GLM_ANSWER_BILINGUAL_PREVIEW=true to enable it.

    Refresh one source's planning metadata without fetching or re-embedding it.
    """
    if not AnswerSettings().answer_bilingual_preview:
        typer.echo(
            "Preview: set GLM_ANSWER_BILINGUAL_PREVIEW=true to refresh language metadata.",
            err=True,
        )
        raise typer.Exit(1)

    from glm.ingest import language_refresh

    async def operation(reg: DatabaseRegistry) -> Any:
        return await language_refresh.refresh(reg, slug, source_id)

    run(operation)


@app.command()
def maintain(
    slug: str,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    from glm.ingest.settings import IngestSettings
    from glm.jobs.worker import Worker

    async def operation(reg: DatabaseRegistry) -> Any:
        if dry_run:
            async with reg.connection(slug) as conn, transaction(conn):
                return await ingestion.maintain_dry_run(
                    conn, IngestSettings().keep_superseded_originals_days
                )
        async with reg.connection(slug) as conn, transaction(conn):
            job = await service.enqueue_maintain(conn, "user:cli", force=True)
        worker = Worker(reg)
        try:
            while True:
                async with reg.connection(slug) as conn, transaction(conn):
                    claimed = await jobs.claim(
                        conn, worker.id, reg.settings.lease_seconds, kinds={"ingest.maintain"}
                    )
                if claimed is None:
                    break
                # Reuse the worker's heartbeat, cancellation and failure handling,
                # including when an older queued maintenance job is claimed first.
                if claimed.id == job.id:
                    claimed.max_attempts = claimed.attempts
                await worker._execute(slug, claimed)
                if claimed.id == job.id:
                    break
            finished = await wait_job(reg, slug, job)
            return {**(finished.result or {}), "dry_run": False, "job_id": finished.id}
        finally:
            worker.stop()

    run(operation)
