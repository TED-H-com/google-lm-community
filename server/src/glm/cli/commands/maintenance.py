"""Explicit job retention configuration; preview is the default."""

from typing import Any

import typer

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import ScheduleSpec
from glm.store import audit, job_retention, schedules

app = typer.Typer(help="Preview and configure job retention / 工作紀錄保留政策")


@app.command("jobs")
def jobs(
    slug: str,
    success_days: int = typer.Option(30, min=1, max=36500),
    failed_days: int = typer.Option(90, min=1, max=36500),
    apply: bool = typer.Option(False, help="Delete one batch after backup / 備份後刪除一批"),
    enable: bool = typer.Option(False, help="Enable hourly bounded cleanup / 啟用每小時分批清理"),
    disable: bool = typer.Option(False, help="Disable cleanup / 停用清理"),
) -> None:
    if enable and disable or disable and apply:
        raise typer.BadParameter("Choose enable or disable; disable cannot apply deletion")

    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            result = (
                {"applied": False, "deleted": 0}
                if disable
                else await job_retention.prune(
                    conn,
                    success_days=success_days,
                    failed_days=failed_days,
                    apply=apply,
                    actor="cli",
                )
            )
            if enable or disable:
                existing = next(
                    (s for s in await schedules.list_schedules(conn) if s.name == "jobs.retention"),
                    None,
                )
                schedule = None
                if enable or existing:
                    schedule = await schedules.upsert(
                        conn,
                        "jobs.retention",
                        "jobs.prune",
                        existing.spec
                        if disable and existing
                        else ScheduleSpec(interval_seconds=3600),
                        existing.payload
                        if disable and existing
                        else {"success_days": success_days, "failed_days": failed_days},
                        enabled=enable,
                        next_run_at=existing.next_run_at if disable and existing else None,
                    )
                await audit.append(
                    conn,
                    "cli",
                    "jobs.retention.configure",
                    detail={
                        "enabled": enable,
                        "policy": schedule.payload if schedule else {},
                    },
                )
                result["schedule"] = schedule.model_dump(mode="json") if schedule else None
            return result

    run(operation)
