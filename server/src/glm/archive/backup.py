"""Nightly backups and database-to-database copies built on export/restore."""

import asyncio
import fcntl
import os
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glm.archive.export import Progress, export_file
from glm.archive.restore import restore_file
from glm.archive.settings import ArchiveSettings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import SESSION_LIMIT_MESSAGE, session_limit

SUFFIX = ".glma"


def stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


def backup_name(slug: str, now: datetime | None = None) -> str:
    return f"{slug}-{stamp(now)}{SUFFIX}"


def _backup_pattern(slug: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(slug)}-(\d{{8}}T\d{{6}}Z)(?:-(\d+))?{re.escape(SUFFIX)}$")


def backup_timestamp(path: Path, slug: str) -> datetime:
    match = _backup_pattern(slug).fullmatch(path.name)
    if match is None:
        raise ValueError(f"Not a backup name for {slug}: {path.name}")
    return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _highest_counter(directory: Path, slug: str, stamp_text: str) -> int:
    """Highest collision counter for this second, or -1 when that second has no backup."""
    pattern = _backup_pattern(slug)
    highest = -1
    for path in directory.iterdir():
        match = pattern.fullmatch(path.name)
        if match is None or match.group(1) != stamp_text:
            continue
        highest = max(highest, int(match.group(2) or 0))
    return highest


def _publish_backup(
    directory: Path, slug: str, staging: Path, keep: int | None
) -> tuple[Path, list[str]]:
    """Take the next name and prune while holding this notebook's advisory lock.

    The lock file is empty. The counter is one above the highest name that exists
    for this second, so a name freed by retention is not reused.
    """
    lock_path = directory / f".{slug}.backup.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            stamp_text = stamp()
            highest = _highest_counter(directory, slug, stamp_text)
            name = (
                f"{slug}-{stamp_text}{SUFFIX}"
                if highest < 0
                else f"{slug}-{stamp_text}-{highest + 1}{SUFFIX}"
            )
            final = directory / name
            os.link(staging, final)
            staging.unlink()
            removed: list[str] = []
            if keep is not None:
                existing = backups_of(directory, slug)
                for old in existing[: max(0, len(existing) - keep)]:
                    if old != final:
                        old.unlink()
                        removed.append(old.name)
            return final, removed
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def backups_of(directory: Path, slug: str) -> list[Path]:
    """This notebook's complete backup files, oldest first by time and collision counter."""
    pattern = _backup_pattern(slug)
    entries = [
        (match, path)
        for path in directory.iterdir()
        if path.is_file() and (match := pattern.fullmatch(path.name)) is not None
    ]
    entries.sort(key=lambda item: (item[0].group(1), int(item[0].group(2) or 0)))
    return [path for _, path in entries]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stale_partials(directory: Path, slug: str) -> list[Path]:
    pattern = re.compile(
        rf"^\.{re.escape(slug)}-\d{{8}}T\d{{6}}Z(?:-\d+)?{re.escape(SUFFIX)}\.(\d+)(?:\.[0-9a-f]+)?\.partial$"
    )
    stale: list[Path] = []
    for p in directory.iterdir():
        if not p.is_file():
            continue
        m = pattern.match(p.name)
        if m is None:
            continue
        pid = int(m.group(1))
        if pid != os.getpid() and not _pid_alive(pid):
            stale.append(p)
    return stale


_SPOOL_FILE_RE = re.compile(
    r"^(?:(?:restore|copy)-.+?(?:-(\d+))?-[0-9a-f]+\.glma"
    r"|\.(?:restore|copy)-.+?\.(\d+)(?:\.[0-9a-f]+)?\.partial)$"
)


def sweep_spool(spool_dir: Path, *, active: set[Path] | None = None) -> int:
    """Remove leftover archive spool files not owned by an active run or another live process."""
    if not spool_dir.exists():
        return 0
    active_set = active or set()
    removed = 0
    for p in list(spool_dir.iterdir()):
        if not p.is_file() or p in active_set:
            continue
        m = _SPOOL_FILE_RE.match(p.name)
        if m is None:
            continue
        pid_str = m.group(1) or m.group(2)
        if pid_str is not None:
            pid = int(pid_str)
            if _pid_alive(pid):
                continue
        p.unlink(missing_ok=True)
        removed += 1
    return removed


async def backup(
    registry: DatabaseRegistry,
    slugs: list[str],
    directory: Path,
    *,
    keep: int | None = None,
    passphrase: str | None = None,
    without_credentials: bool | None = None,
    plain_credentials: bool = False,
    progress: Callable[[str], Progress] | None = None,
    settings: ArchiveSettings | None = None,
) -> list[dict[str, Any]]:
    """One verified file per notebook; older files beyond ``keep`` go only after that."""
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
    effective_without = (
        without_credentials
        if without_credentials is not None
        else (passphrase is None and not plain_credentials)
    )
    results: list[dict[str, Any]] = []
    for slug in slugs:
        staging = directory / f".{slug}.incoming.{os.getpid()}.{secrets.token_hex(6)}{SUFFIX}"
        try:
            for stale in _stale_partials(directory, slug):
                stale.unlink(missing_ok=True)
            summary = await export_file(
                registry,
                slug,
                staging,
                without_credentials=effective_without,
                passphrase=passphrase,
                verify=True,
                actor="user:backup",
                settings=settings,
                progress=progress(slug) if progress else (lambda _: None),
            )
            path, removed = await asyncio.to_thread(_publish_backup, directory, slug, staging, keep)
            results.append(
                {
                    "slug": slug,
                    "ok": True,
                    "file": str(path),
                    "bytes": summary.get("bytes"),
                    "rows": summary.get("rows"),
                    "seconds": summary.get("seconds"),
                    "encrypted": bool(summary.get("encrypted", passphrase is not None)),
                    "without_credentials": bool(
                        summary.get("without_credentials", effective_without)
                    ),
                    "verified": summary.get("verified", False),
                    "removed": removed,
                }
            )
        except Exception as exc:
            staging.unlink(missing_ok=True)
            results.append(
                {
                    "slug": slug,
                    "ok": False,
                    "encrypted": passphrase is not None,
                    "without_credentials": effective_without,
                    "error": _message(exc),
                }
            )
    return results


def _message(exc: BaseException) -> str:
    if session_limit(exc):
        return SESSION_LIMIT_MESSAGE
    text = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
    if isinstance(exc, KeyError):
        text = f"unknown notebook {exc.args[0]!r} (not in the databases file)"
    return text.splitlines()[0]


def _spool_bytes(spool_dir: Path) -> int:
    spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return sum(p.stat().st_size for p in spool_dir.iterdir() if p.is_file())


async def copy(
    registry: DatabaseRegistry,
    source: str,
    target: str,
    *,
    with_credentials: bool = False,
    without_credentials: bool | None = None,
    spool_dir: Path,
    progress: Progress = lambda _: None,
    settings: ArchiveSettings | None = None,
    actor: str = "user:cli",
) -> dict[str, Any]:
    """Database to database through a private temporary archive that is always deleted."""
    effective_with = (
        with_credentials
        if without_credentials is None
        else (with_credentials and not without_credentials)
    )
    cfg = settings or ArchiveSettings()
    await asyncio.to_thread(sweep_spool, spool_dir)
    existing_spool = await asyncio.to_thread(_spool_bytes, spool_dir)
    if existing_spool >= cfg.max_spool_bytes:
        from glm.archive.errors import ArchiveTooLarge

        raise ArchiveTooLarge(
            f"The spool directory {spool_dir} already holds {existing_spool} bytes "
            f"(limit {cfg.max_spool_bytes} bytes)."
        )
    path = spool_dir / f"copy-{source}-{os.getpid()}-{secrets.token_hex(6)}{SUFFIX}"
    published = False
    try:
        exported = await export_file(
            registry,
            source,
            path,
            without_credentials=not effective_with,
            verify=False,
            actor=actor,
            settings=settings,
            progress=progress,
            spool_limit=cfg.max_spool_bytes,
        )
        published = True
        restored = await restore_file(
            registry,
            target,
            path,
            with_credentials=effective_with,
            actor=actor,
            settings=settings,
            progress=progress,
        )
        return {"source": source, "target": target, "export": exported, "restore": restored}
    finally:
        if published:
            path.unlink(missing_ok=True)
        await asyncio.to_thread(sweep_spool, spool_dir)
