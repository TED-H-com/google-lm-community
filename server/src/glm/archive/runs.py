"""Restores started over HTTP run as tasks in the server process, independent of the request.

A browser can close and come back: the run keeps going and its status (here, and in the
notebook's ``ARCHIVE_RESTORE`` mark for other processes) can be followed again.
"""

import asyncio
import contextlib
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glm.archive.backup import sweep_spool
from glm.archive.errors import ArchiveError
from glm.archive.export import utc
from glm.archive.restore import restore_file
from glm.archive.settings import ArchiveSettings
from glm.db.registry import DatabaseRegistry
from glm.dto import new_id

logger = logging.getLogger(__name__)
TERMINAL = frozenset({"succeeded", "failed", "incomplete"})


@dataclass
class RestoreRun:
    slug: str
    actor: str
    archive: dict[str, Any]
    id: str = field(default_factory=new_id)
    state: str = "running"
    phase: str = "preparing"
    progress: dict[str, Any] = field(default_factory=dict)
    verification: dict[str, Any] | None = None
    reembedding: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    version: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    def update(self, event: dict[str, Any]) -> None:
        self.phase = event.get("phase") or self.phase
        for key in ("table", "tables_done", "tables_total", "rows_done", "rows_total",
                    "bytes_done", "bytes_total"):  # fmt: skip
            if key in event:
                self.progress[key] = event[key]
        self.touch()

    def touch(self) -> None:
        self.version += 1
        self.changed.set()

    def status(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "phase": self.phase,
            "archive": self.archive,
            "progress": _progress(self.progress),
            "verification": self.verification,
            "reembedding": self.reembedding,
            "credentials": self.credentials,
            "error": self.error,
            "started_at": utc(self.started_at),
            "finished_at": utc(self.finished_at),
            "actor": self.actor,
        }


def _progress(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "table": value.get("table"),
        "tables_done": int(value.get("tables_done") or 0),
        "tables_total": int(value.get("tables_total") or 0),
        "rows_done": int(value.get("rows_done") or 0),
        "rows_total": int(value.get("rows_total") or 0),
        "bytes_done": int(value.get("bytes_done") or 0),
        "bytes_total": int(value.get("bytes_total") or 0),
    }


def status_from_mark(mark: dict[str, Any], settings: ArchiveSettings) -> dict[str, Any]:
    """A restore known only from the notebook's mark (another process, or one that died)."""
    age = mark.get("age_seconds")
    running = (
        mark["state"] in ("restoring", "migrating")
        and age is not None
        and age < settings.running_seconds
    )
    archive = mark.get("archive") or {}
    return {
        "id": mark["restore_id"],
        "state": "running" if running else "incomplete",
        "phase": mark.get("phase") or "preparing",
        "archive": {
            "notebook_title": archive.get("notebook_title"),
            "notebook_id": archive.get("notebook_id"),
            "created_at": archive.get("created_at"),
            "without_credentials": bool(archive.get("without_credentials")),
            "encrypted": bool(archive.get("encrypted")),
            "bytes": archive.get("bytes") or 0,
        },
        "progress": _progress(mark.get("progress") or {}),
        "verification": None,
        "reembedding": None,
        "error": None
        if running
        else {
            "code": "restore_incomplete",
            "detail": "The restore stopped before it finished. "
            "Run the restore again with the same archive to start over. "
            "/ 還原未完成。請使用相同的封存檔重新執行還原。",
        },
        "started_at": utc(mark.get("started_at")),
        "finished_at": None,
        "actor": mark.get("actor"),
    }


class RestoreRuns:
    """The latest run per notebook in this process."""

    def __init__(self, spool_dir: Path | None = None) -> None:
        self.runs: dict[str, RestoreRun] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.active_files: set[Path] = set()
        if spool_dir is not None:
            with contextlib.suppress(OSError):
                sweep_spool(spool_dir, active=self.active_files)

    def sweep(self, spool_dir: Path) -> int:
        with contextlib.suppress(OSError):
            return sweep_spool(spool_dir, active=self.active_files)
        return 0

    def lock(self, slug: str) -> asyncio.Lock:
        return self._locks[slug]

    def get(self, slug: str) -> RestoreRun | None:
        return self.runs.get(slug)

    def running(self, slug: str) -> bool:
        run = self.runs.get(slug)
        return run is not None and run.state == "running"

    def start(
        self,
        registry: DatabaseRegistry,
        slug: str,
        path: Path,
        *,
        passphrase: str | None,
        with_credentials: bool = False,
        archive: dict[str, Any],
        summary: dict[str, Any],
        actor: str,
        settings: ArchiveSettings,
    ) -> RestoreRun:
        self.active_files.add(path)
        run = RestoreRun(slug=slug, actor=actor, archive=summary)
        run.progress.update({"bytes_total": summary.get("bytes") or 0})

        async def work() -> None:
            try:
                result = await restore_file(
                    registry,
                    slug,
                    path,
                    passphrase=passphrase,
                    with_credentials=with_credentials,
                    actor=actor,
                    progress=run.update,
                    settings=settings,
                    restore_id=run.id,
                    archive=archive,
                )
                run.result = result
                run.verification = result.get("verification")
                run.reembedding = result.get("reembedding")
                run.credentials = result.get("credentials")
                if isinstance(result.get("archive"), dict):
                    run.archive["without_credentials"] = bool(
                        result["archive"].get("without_credentials")
                    )
                run.state, run.phase = "succeeded", "done"
            except ArchiveError as exc:
                logger.exception("Restore failed")
                run.state = "failed"
                run.error = {
                    "code": exc.code,
                    "detail": "The restore failed; check the server log. "
                    "/ 還原失敗，請查看伺服器日誌。",
                }
            except asyncio.CancelledError:
                run.state = "incomplete"
                run.error = {
                    "code": "restore_incomplete",
                    "detail": "The server stopped during the restore. Run it again to start over.",
                }
                raise
            except Exception:  # pragma: no cover - defensive
                logger.exception("Restore failed")
                run.state = "failed"
                run.error = {
                    "code": "restore_failed",
                    "detail": "The restore failed; check the server log. "
                    "/ 還原失敗，請查看伺服器日誌。",
                }
            finally:
                run.finished_at = datetime.now(UTC)
                self.active_files.discard(path)
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(path.unlink, missing_ok=True)
                    await asyncio.to_thread(self.sweep, path.parent)
                run.touch()

        run.task = asyncio.create_task(work(), name=f"archive-restore-{slug}")
        registry.track_background(run.task)
        self.runs[slug] = run
        return run
