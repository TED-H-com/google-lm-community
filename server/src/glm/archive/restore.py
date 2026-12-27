"""Restore: turn an archive back into a notebook in a prepared, empty notebook database.

Sequence (each step's purpose is in docs/api/archive.md):

1.  Verify the whole file without touching the database (damage refuses here).
2.  Check versions: every migration in the archive must be known here; newer archives refuse.
3.  Check the target: prepared by ``glm db bootstrap``/``init``, and empty unless ``replace``.
4.  Mark the target incomplete (``ARCHIVE_RESTORE`` row, committed) and take it out of service.
5.  Drop every schema object but the mark and the embedding model, re-run exactly the archive's
    migrations, and hold the journal at a sentinel checksum: the notebook reports
    ``needs_migration`` and ``glm db migrate`` refuses until the restore finishes.
6.  Load every table in dependency order with array inserts, committing per batch.
7.  Check a keyword and a nearest-neighbour search; verify every table against the manifest.
8.  Clear what described the snapshot moment, add the audit entry, release the journal, apply
    any migrations newer than the archive (exactly as an in-place upgrade would), clear the mark.

An interrupted restore leaves the mark; running it again starts over from step 4.
"""

import asyncio
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from pathlib import Path
from typing import Any, BinaryIO

import oracledb

from glm.archive import catalog, fence, spool
from glm.archive.codec import STREAMED, RowDigest, TableSum, parse_json
from glm.archive.errors import (
    ArchiveDamaged,
    ArchiveError,
    ArchiveTooLarge,
    ArchiveTooNew,
    ConfirmationMismatch,
    NotEmpty,
    NotPrepared,
    RestoreFailed,
    RestoreIncomplete,
    RestoreRunning,
    SchemaMismatch,
    VerificationFailed,
)
from glm.archive.export import utc
from glm.archive.settings import ArchiveSettings
from glm.archive.verify import _open_reader, verify_stream
from glm.archive.verify import verify_file as verify_file
from glm.asyncio_tools import protected
from glm.db import migrations, models
from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, identifier, transaction
from glm.dto import new_id
from glm.embed import for_set
from glm.embed.fake import FakeEmbedder
from glm.store import archive as store
from glm.store import archive_links, audit, ingestion, jobs, learn_content, vectors

Progress = Callable[[dict[str, Any]], None]
AfterTable = Callable[[str, int], Awaitable[None] | None]
SENTINEL = "restore-in-progress".ljust(64, "-")
HEARTBEAT_SECONDS = 5.0
logger = logging.getLogger(__name__)


def _quiet(_: dict[str, Any]) -> None:
    return None


def _estimated_restore_bytes(archive: dict[str, Any], file_bytes: int) -> int:
    """Allow for schema, table/LOB allocation and rebuilt indexes, conservatively."""
    payload = max(int(archive.get("inflated_bytes") or 0), file_bytes)
    row_count = sum(int(table["rows"]) for table in archive["contents"].values())
    # The manifest has no per-column byte counts. Charge the whole payload to each
    # index class so that text, vectors, and LOBs are not assumed to be free.
    schema = 64 * 1024**2
    tables_and_lobs = 2 * payload + 4096 * row_count
    ordinary_indexes = payload
    text_indexes = 2 * payload
    vector_indexes = payload
    return schema + tables_and_lobs + ordinary_indexes + text_indexes + vector_indexes


def compatible(archive: dict[str, Any], migrations_dir: Path | None = None) -> set[int]:
    """The archive's migration versions, if this installation can restore it."""
    for key in ("notebook", "software", "snapshot"):
        val = archive.get(key)
        if val is not None and not isinstance(val, dict):
            raise ArchiveDamaged(f"Damaged archive: invalid {key} in header")
    raw_migrations = archive.get("migrations", [])
    if not isinstance(raw_migrations, list):
        raise ArchiveDamaged("Damaged archive: invalid migrations in header")
    available = {m.version: m for m in migrations.discover(migrations_dir)}
    newest_here = max(available, default=0)
    unknown, different = [], []
    versions: set[int] = set()
    for item in raw_migrations:
        if not isinstance(item, dict):
            raise ArchiveDamaged("Damaged archive: invalid migration entry in header")
        ver = item.get("version")
        name = item.get("name")
        csum = item.get("checksum")
        if (
            not isinstance(ver, int)
            or isinstance(ver, bool)
            or not isinstance(name, str)
            or not isinstance(csum, str)
        ):
            raise ArchiveDamaged("Damaged archive: invalid migration entry in header")
        if ver in versions:
            raise ArchiveDamaged("Damaged archive: duplicate migration version in header")
        versions.add(ver)
        migration = available.get(ver)
        if migration is None:
            unknown.append(name)
        elif migration.name != name or migration.checksum != csum:
            different.append(name)
    if unknown:
        software = archive.get("software")
        made_by = (
            software.get("version", "a newer version")
            if isinstance(software, dict)
            else "a newer version"
        )
        raise ArchiveTooNew(
            f"This archive was made by google-lm {made_by}, whose schema includes "
            f"{', '.join(unknown)}; this installation only knows migrations up to "
            f"{newest_here:03d}. Install google-lm {made_by} or newer, then import again."
        )
    if different:
        raise SchemaMismatch(
            f"Migration {', '.join(different)} in this archive differs from this installation's "
            "copy; restore it with the google-lm version that made it."
        )
    if 1 not in versions:
        raise SchemaMismatch("The archive's migration history is incomplete")
    # Features have disjoint migration ranges. An older installation can lack a
    # migration below its highest version; normal migrate() explicitly supports gaps.
    raw_sets = archive.get("embedding_sets", [])
    if not isinstance(raw_sets, list):
        raise ArchiveDamaged("Damaged archive: invalid embedding_sets in header")
    for item in raw_sets:
        if not isinstance(item, dict):
            raise ArchiveDamaged("Damaged archive: invalid embedding_set entry")
        try:
            vec_name = identifier(str(item["table_name"]))
            dims = int(item["dims"])
        except Exception as exc:
            raise ArchiveDamaged("Damaged archive: invalid embedding_set entry") from exc
        if not vec_name.startswith("CHUNK_VEC_") or not (1 <= dims <= 65535):
            raise SchemaMismatch(
                f"Embedding set table {vec_name!r} is not a valid CHUNK_VEC_ vector table."
            )
    raw_tables = archive.get("tables")
    if not isinstance(raw_tables, list):
        raise ArchiveDamaged("Damaged archive: invalid table list")
    seen_tables: set[str] = set()
    for t in raw_tables:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str):
            raise ArchiveDamaged("Damaged archive: invalid table entry")
        t_name = t["name"]
        if t_name in seen_tables:
            raise ArchiveDamaged(f"Damaged archive: duplicate table {t_name} in header")
        seen_tables.add(t_name)
        if t_name in store.JOURNAL_TABLES or t_name in (store.MARK_TABLE, store.CLOCK_TABLE):
            raise SchemaMismatch(
                f"Table {t_name} is in the archive but not in this notebook's archivable schema."
            )
    return versions


def _validate_archive_schema(
    archive: dict[str, Any], target_schema: dict[str, dict[str, str]]
) -> None:
    allowed = dict(target_schema)
    for item in archive.get("embedding_sets", []):
        vec_name = identifier(str(item["table_name"]))
        if not vec_name.startswith("CHUNK_VEC_"):
            raise SchemaMismatch(
                f"Embedding set table {vec_name!r} is not a valid CHUNK_VEC_ vector table."
            )
        allowed.setdefault(vec_name, {"CHUNK_ID": "text", "EMBEDDING": "vector"})
    seen_tables: set[str] = set()
    for table in archive.get("tables", []):
        name = table["name"]
        if name in seen_tables:
            raise ArchiveDamaged(f"Damaged archive: duplicate table {name} in header")
        seen_tables.add(name)
        if name not in allowed:
            raise SchemaMismatch(
                f"Table {name} is in the archive but not in this notebook's archivable schema."
            )
        have = allowed[name]
        seen_cols: set[str] = set()
        for col in table.get("columns", []):
            col_name = col["name"]
            if col_name in seen_cols:
                raise ArchiveDamaged(
                    f"Damaged archive: duplicate column {name}.{col_name} in header"
                )
            seen_cols.add(col_name)
            if have.get(col_name) != col.get("kind"):
                raise SchemaMismatch(
                    f"Column {name}.{col_name} differs between the archive and this "
                    "notebook's schema."
                )


async def target_state(
    conn: Connection, migrations_dir: Path | None = None, *, for_restore: bool = False
) -> dict[str, Any]:
    """Inspect a target, holding its fence until the caller commits or rolls back."""
    from glm.store import archive_fence

    # Serialize preflight through set_mark's commit. A second importer must see the
    # winner's mark before reading any table that the winner can drop. Use exclusive
    # admission from the start so two preflights cannot deadlock upgrading shared locks.
    if for_restore:
        if await store.has_table(conn, "ARCHIVE_FENCE"):
            await archive_fence.exclusive(conn)
    else:
        # Status inspection stays compatible with ordinary DDL's shared barrier.
        await archive_fence.shared(conn)
    mark = await store.restore_mark(conn)
    if mark is not None:
        return {"state": "restoring", "mark": mark, "empty": None, "content": []}
    try:
        applied = await store.journal(conn)
    except Exception:
        applied = None
    if applied is None or not applied or not await store.has_table(conn, store.MARK_TABLE):
        return {"state": "uninitialized", "mark": None, "empty": None, "content": []}
    known = {(m.version, m.name, m.checksum) for m in migrations.discover(migrations_dir)}
    applied_set = {(r["version"], r["name"], r["checksum"]) for r in applied}
    if not applied_set <= known or (migrations_dir is None and applied_set != known):
        return {"state": "needs_migration", "mark": None, "empty": None, "content": []}
    book = await store.notebook_row(conn)
    if book is None:
        return {"state": "uninitialized", "mark": None, "empty": None, "content": []}
    tables = await store.dictionary(conn)
    sets = await vectors.list_sets(conn)
    planned = catalog.plan(
        tables, vector_tables={identifier(s.table_name) for s in sets}, without_credentials=False
    )
    candidates = [
        name
        for name in tables
        if name not in store.JOURNAL_TABLES
        and name not in {store.MARK_TABLE, store.CLOCK_TABLE, "ARCHIVE_FENCE", "ARCHIVE_SEED_ROWS"}
    ]
    present = await store.first_rows(conn, candidates)
    occupied = [t for t in candidates if present.get(t)]
    counts = await store.count_rows(conn, occupied) if occupied else {}
    seeds = await store.unchanged_seed_counts(conn, set(occupied))
    content = [t for t in occupied if counts[t] > seeds.get(t, 0)]
    return {
        "state": "ready",
        "mark": None,
        "notebook": book,
        "empty": not content,
        "content": [{"table": t.lower(), "rows": counts.get(t, 0)} for t in content],
        "schema": {t.name: {c.name: c.kind for c in t.columns} for t in planned},
        "credential_columns": {t.name: sorted(t.redacted) for t in planned if t.redacted},
        "credential_tables": {
            t.name: t.omitted
            for t in catalog.plan(
                tables,
                vector_tables={identifier(s.table_name) for s in sets},
                without_credentials=True,
            )
            if t.omitted
        },
        "applied_versions": {r["version"] for r in applied},
    }


async def _embedding(conn: Connection) -> dict[str, Any] | None:
    try:
        item = await vectors.active(conn)
    except LookupError:
        return None
    return {
        "provider": item.provider,
        "model": item.model,
        "dims": item.dims,
        "params": item.params,
        "model_sha256": models.MODEL_SHA256
        if item.provider == "oracle_onnx" and item.model == models.MODEL_NAME
        else None,
    }


def _archive_summary(
    archive: dict[str, Any], path: Path, *, with_credentials: bool = False
) -> dict[str, Any]:
    raw_nb = archive.get("notebook")
    if raw_nb is not None and not isinstance(raw_nb, dict):
        raise ArchiveDamaged("Damaged archive: invalid notebook in header")
    notebook = raw_nb or {}
    return {
        "notebook_id": notebook.get("id"),
        "notebook_title": notebook.get("title"),
        "created_at": archive.get("created_at"),
        "snapshot": archive.get("snapshot"),
        "software": archive.get("software"),
        "schema_version": archive.get("schema_version"),
        "without_credentials": not with_credentials,
        "encrypted": archive.get("encrypted", False),
        "bytes": archive.get("file_bytes"),
        "file": path.name,
    }


class _Beat:
    """Progress reporting plus a periodic heartbeat in the restore mark."""

    def __init__(
        self,
        session: Callable[[], AbstractAsyncContextManager[Connection]],
        progress: Progress,
        calls: store.Calls,
        restore_id: str | None = None,
        *,
        window: float = 0,
        timeout: float = 10,
        claimed_at: float | None = None,
    ) -> None:
        self.session, self.progress, self.calls, self.restore_id = (
            session,
            progress,
            calls,
            restore_id,
        )
        self.last = 0.0
        self.success = time.monotonic() if claimed_at is None else claimed_at
        self.window, self.timeout = window, timeout
        self.interval = min(HEARTBEAT_SECONDS, window / 3) if window else HEARTBEAT_SECONDS
        # Reserve the next interval, the ENTIRE attempt (acquire/update/commit), and
        # up to five seconds for cancelling work (SafeConnection._quiet takes <=2.5s).
        # Use the start of a successful call, never its completion: Oracle's timestamp
        # can precede the acknowledgement. DATE arithmetic in takeover can round by 1s.
        self.margin = self.interval + timeout + max(1.0, min(5.0, window / 3))
        self.error: Exception | None = None
        self.state: dict[str, Any] = {}
        self.lock = asyncio.Lock()
        self.finished = False

    async def __call__(self, force: bool = False, **state: Any) -> None:
        self.state.update(state)
        self.progress(dict(self.state))
        async with self.lock:
            now = time.monotonic()
            if self.error is not None:
                if not self.window or now - self.success >= self.window - self.margin:
                    raise self.error
                if now - self.last < self.interval:
                    return
            if not self.finished and (force or now - self.last >= self.interval):
                self.last = now
                try:
                    async with asyncio.timeout(self.timeout), self.session() as conn:
                        updated = await store.update_mark(
                            conn,
                            restore_id=self.restore_id,
                            phase=self.state.get("phase"),
                            progress=self.state,
                        )
                        if self.restore_id is not None and updated == 0:
                            raise RestoreRunning("Another restore took ownership of this notebook")
                        await conn.commit()
                except (oracledb.Error, TimeoutError) as exc:
                    code = getattr(exc.args[0], "full_code", "") if exc.args else ""
                    if not isinstance(exc, TimeoutError) and code not in {
                        "DPY-4024",
                        "DPY-4011",
                        "DPY-1001",
                        "DPY-6000",  # Listener temporarily refuses the replacement session.
                        "DPY-6005",  # Reconnecting after a lost link failed.
                        "ORA-03113",
                        "ORA-03114",
                        "ORA-03135",
                    }:
                        raise
                    # The exception leaves session() before being caught, so the pool
                    # discards it even when DPY-4024 left the connection apparently healthy.
                    self.error = exc
                    self.last = time.monotonic()
                    if not self.window or self.last - self.success >= self.window - self.margin:
                        raise
                    return
                self.success = now
                self.error = None
                self.calls.statements += 1
                self.calls.commits += 1

    async def finish(self) -> None:
        async with self.lock:
            self.finished = True

    async def renew(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            await self(force=True)


async def _leased(work: Awaitable[dict[str, Any]], beat: _Beat, seconds: float) -> dict[str, Any]:
    """Keep renewal independent of long driver calls; join both tasks on every exit."""
    operation = asyncio.ensure_future(work)
    heartbeat = asyncio.create_task(beat.renew(min(5.0, seconds / 3) if seconds else 5.0))
    try:
        done, _ = await asyncio.wait((operation, heartbeat), return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            heartbeat.result()
        return await operation
    finally:

        async def stop() -> None:
            operation.cancel()
            heartbeat.cancel()
            await asyncio.gather(operation, heartbeat, return_exceptions=True)

        await protected(stop())


@fence.maintenance
async def restore_file(
    registry: DatabaseRegistry,
    slug: str,
    path: Path,
    *,
    passphrase: str | None = None,
    with_credentials: bool = False,
    replace: bool = False,
    confirm: str | None = None,
    verify: bool = True,
    actor: str = "user:cli",
    progress: Progress = _quiet,
    settings: ArchiveSettings | None = None,
    migrations_dir: Path | None = None,
    restore_id: str | None = None,
    after_table: AfterTable | None = None,
    archive: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Restore ``path`` into notebook ``slug``; see the module docstring for the sequence.

    A supplied manifest cannot establish the identity of the file now at ``path``. Always verify
    a private snapshot and restore from that same open file.
    """
    from glm.archive.backup import sweep_spool

    settings = settings or ArchiveSettings()
    spool_dir = registry.settings.spool_dir.expanduser()
    spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    await asyncio.to_thread(sweep_spool, spool_dir)
    reservation_path = spool_dir / (
        f".restore-snapshot.{os.getpid()}.{secrets.token_hex(6)}.partial"
    )
    descriptor = os.open(reservation_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with (
            os.fdopen(descriptor, "w+b") as reservation,
            tempfile.TemporaryFile(dir=spool_dir) as snapshot,
        ):

            def copy_input() -> None:
                with path.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        spool.reserve(spool_dir, reservation, len(chunk), settings.max_spool_bytes)
                        snapshot.write(chunk)
                snapshot.flush()
                snapshot.seek(0)

            await protected(asyncio.to_thread(copy_input))
            return await _restore_snapshot(
                registry,
                slug,
                path,
                snapshot,
                passphrase=passphrase,
                with_credentials=with_credentials,
                replace=replace,
                confirm=confirm,
                verify=verify,
                actor=actor,
                progress=progress,
                settings=settings,
                migrations_dir=migrations_dir,
                restore_id=restore_id,
                after_table=after_table,
            )
    finally:
        reservation_path.unlink(missing_ok=True)


async def _restore_snapshot(
    registry: DatabaseRegistry,
    slug: str,
    path: Path,
    snapshot: BinaryIO,
    *,
    passphrase: str | None,
    with_credentials: bool,
    replace: bool,
    confirm: str | None,
    verify: bool,
    actor: str,
    progress: Progress,
    settings: ArchiveSettings | None,
    migrations_dir: Path | None,
    restore_id: str | None,
    after_table: AfterTable | None,
) -> dict[str, Any]:
    settings = settings or ArchiveSettings()
    calls = store.Calls()
    restore_id = restore_id or new_id()
    timings: dict[str, float] = {}
    started = time.monotonic()
    total_bytes = snapshot.seek(0, 2)
    progress({"phase": "verifying", "bytes_done": 0, "bytes_total": total_bytes})
    archive = await protected(
        asyncio.to_thread(
            lambda: verify_stream(
                snapshot,
                passphrase,
                lambda done: progress(
                    {"phase": "verifying", "bytes_done": done, "bytes_total": total_bytes}
                ),
                settings=settings,
            )
        )
    )
    timings["verify_file"] = time.monotonic() - started
    versions = compatible(archive, migrations_dir)
    summary = _archive_summary(archive, path, with_credentials=with_credentials)
    entries = await registry.entries()
    entry = entries.get(slug)
    quota_gb = entry.quota_gb if entry is not None else 20.0
    if registry.settings.pool_max < 2:
        raise NotPrepared(
            "Restoring requires at least two sessions: set GLM_POOL_MAX (API) or "
            "GLM_CLIENT_POOL_MAX (CLI) to 2 or more / 還原至少需要兩條連線：請將 "
            "GLM_POOL_MAX（API）或 GLM_CLIENT_POOL_MAX（CLI）設為 2 以上。"
        )
    # A heartbeat that is late must stop the restore before its mark looks abandoned, so its calls
    # get a third of that window. With no window (0: a mark is never taken as running) there is
    # nothing to stay inside, and a sub-second limit would only fail restores on a busy database.
    window = settings.running_seconds
    lease_timeout = min(10.0, max(0.5, window / 3)) if window else 10.0
    async with AsyncExitStack() as sessions:
        conn = await sessions.enter_async_context(
            store.session(registry, slug, call_timeout=settings.call_timeout)
        )
        try:
            available_bytes = await store.target_available_bytes(conn, quota_gb)
        except oracledb.Error as exc:
            raise ArchiveTooLarge(
                f"The restore into {slug} was refused before anything was deleted because "
                "the database quota could not be read. Nothing was changed. "
                f"還原至 {slug} 已在刪除任何內容之前拒絕，因為無法讀取資料庫配額。內容沒有變更。"
            ) from exc
        calls.statements += 1
        required_bytes = _estimated_restore_bytes(archive, total_bytes)
        if required_bytes > available_bytes:
            raise ArchiveTooLarge(
                f"Restoring this archive is estimated to require {required_bytes} bytes, which "
                f"exceeds the available space ({available_bytes} bytes of the {quota_gb:g} GB "
                f"quota) in notebook {slug}."
            )
        state = await target_state(conn, migrations_dir, for_restore=True)
        calls.statements += 8
        replaced = None
        if state["state"] == "restoring":
            mark = state["mark"]
            age = float(mark["age_seconds"] or 0)
            if mark["state"] in ("restoring", "migrating") and age < _running_seconds(settings):
                raise RestoreRunning(
                    f"A restore into {slug} appears to be running (started "
                    f"{utc(mark['started_at'])} by {mark['actor']}, last progress {int(age)} s "
                    "ago). If that process was "
                    "stopped, wait a minute and run the import again."
                )
            target = dict(mark["target"] or {})
            if not target.get("dropped", True):
                prior_content = target.get("content") or []
                if prior_content:
                    listed = ", ".join(f"{c['table']} ({c['rows']})" for c in prior_content)
                    if not replace:
                        raise NotEmpty(
                            f"Notebook {slug} already holds content ({listed}). Restore into an "
                            "empty notebook, or replace this one with --replace."
                        )
                    if confirm != slug:
                        raise ConfirmationMismatch(
                            f"Replacing {slug} deletes its content; confirm by typing the slug "
                            f"(or pass --yes-replace {slug})."
                        )
                    target["replaced"] = {
                        **(target.get("notebook") or {}),
                        "content": prior_content,
                    }
        elif state["state"] != "ready":
            raise NotPrepared(
                f"Notebook {slug} is {state['state']}. Prepare an empty notebook database with "
                f"`glm db bootstrap {slug} ...` and `glm db init {slug} --title ...`, then import."
            )
        else:
            if not state["empty"]:
                listed = ", ".join(f"{c['table']} ({c['rows']})" for c in state["content"])
                if not replace:
                    raise NotEmpty(
                        f"Notebook {slug} already holds content ({listed}). Restore into an "
                        "empty notebook, or replace this one with --replace."
                    )
                if confirm != slug:
                    raise ConfirmationMismatch(
                        f"Replacing {slug} deletes its content; confirm by typing the slug "
                        f"(or pass --yes-replace {slug})."
                    )
                replaced = {**state["notebook"], "content": state["content"]}
            target = {
                "embedding": await _embedding(conn),
                "model_present": await models.present(conn),
                "replaced": replaced,
                "schema": state.get("schema"),
                "credential_columns": state.get("credential_columns", {}),
                "credential_tables": state.get("credential_tables", {}),
                "applied_versions": sorted(state.get("applied_versions", ())),
                "empty": bool(state.get("empty")),
                "content": state.get("content", []),
                "notebook": state.get("notebook"),
                "dropped": False,
            }
        target_schema = target.get("schema")
        applied_versions = set(target.get("applied_versions") or ())
        if not isinstance(target_schema, dict) or not versions <= applied_versions:
            raise NotPrepared(
                "The target must have every migration in the archive before restoring. "
                "Run glm db migrate on an intact target, or prepare a new empty notebook."
            )
        _validate_archive_schema(archive, target_schema)
        claimed_at = time.monotonic()
        claimed = await store.set_mark(
            conn,
            restore_id=restore_id,
            state="restoring",
            phase="preparing",
            actor=actor,
            archive=summary,
            target=target,
            running_seconds=_running_seconds(settings),
        )
        if not claimed:
            other = await store.restore_mark(conn)
            other_actor = (other or {}).get("actor") or "another process"
            raise RestoreRunning(
                f"A restore into {slug} is already running (started by {other_actor}). "
                "Wait for it to finish before importing again."
            )
        registry.invalidate(slug)
        marked_at = time.monotonic()
        beat = _Beat(
            lambda: store.session(registry, slug, call_timeout=lease_timeout),
            progress,
            calls,
            restore_id=restore_id,
            window=window,
            timeout=lease_timeout,
            claimed_at=claimed_at,
        )
        try:
            result = await _leased(
                _rebuild(
                    conn,
                    registry=registry,
                    slug=slug,
                    path=path,
                    snapshot=snapshot,
                    passphrase=passphrase,
                    with_credentials=with_credentials,
                    archive=archive,
                    versions=versions,
                    target=target,
                    verify=verify,
                    actor=actor,
                    restore_id=restore_id,
                    settings=settings,
                    migrations_dir=migrations_dir,
                    beat=beat,
                    calls=calls,
                    marked_at=marked_at,
                    after_table=after_table,
                    timings=timings,
                    total_bytes=total_bytes,
                ),
                beat,
                settings.running_seconds,
            )
        except BaseException as exc:
            logger.error("Restore stopped", exc_info=(type(exc), exc, exc.__traceback__))

            # Both sessions may have been interrupted. Return them before acquiring a
            # clean one, also when the pool has only the two required slots.
            async def fail(error: BaseException) -> None:
                async with asyncio.timeout(15):
                    await sessions.aclose()
                    async with store.session(registry, slug, call_timeout=10) as failure_conn:
                        await _mark_failed(failure_conn, error, restore_id=restore_id)

            try:
                await protected(fail(exc))
            except Exception:
                logger.exception("Could not record the failed restore state")
                raise RestoreFailed(
                    f"The restore into {slug} stopped. "
                    "Its failed state could not be recorded. "
                    "The restore mark may still say restoring; "
                    "inspect archive status before retrying. "
                    "/ 還原失敗，無法記錄失敗狀態；重試前請檢查封存狀態。"
                ) from exc
            finally:
                registry.invalidate(slug)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, ArchiveError):
                raise type(exc)(
                    "The restore failed; check the server log. / 還原失敗，請查看伺服器日誌。"
                    " The notebook is marked incomplete; run the same import again to start over. "
                    "/ 筆記本標記為未完成，請使用相同的封存檔重新匯入。"
                ) from exc
            if isinstance(exc, Exception):
                raise RestoreFailed(
                    f"The restore into {slug} stopped. "
                    "The notebook is marked incomplete; run the same import again to start over. "
                    "/ 還原失敗，筆記本標記為未完成；請使用相同的封存檔重新匯入。"
                ) from exc
            raise
        registry.invalidate(slug)
    timings["total"] = time.monotonic() - started
    cred_info = result.get("credentials") or {}
    summary["without_credentials"] = not with_credentials or (
        cred_info.get("rows_loaded", 0) == 0 and cred_info.get("values_loaded", 0) == 0
    )
    result.update(
        {
            "restore_id": restore_id,
            "slug": slug,
            "archive": summary,
            "seconds": {k: round(v, 3) for k, v in timings.items()},
            "calls": calls.as_dict(),
        }
    )
    return result


def _running_seconds(settings: ArchiveSettings) -> float:
    return settings.running_seconds


async def _mark_failed(
    conn: Connection, exc: BaseException, *, restore_id: str | None = None
) -> None:
    updated = await store.update_mark(
        conn,
        restore_id=restore_id,
        state="failed",
        error="The restore stopped before it finished. / 還原未完成。",
    )
    if updated != 1:
        raise RestoreRunning("The restore mark is missing or belongs to another restore")
    await conn.commit()


@fence.maintenance
async def clear_restore_mark(
    registry: DatabaseRegistry,
    slug: str,
    *,
    settings: ArchiveSettings | None = None,
    migrations_dir: Path | None = None,
) -> dict[str, Any]:
    """Inspect a notebook's restore mark and schema; clear only when intact."""
    settings = settings or ArchiveSettings()
    async with store.session(registry, slug, call_timeout=settings.call_timeout) as conn:
        mark = await store.restore_mark(conn)
        if mark is None:
            return {
                "slug": slug,
                "cleared": False,
                "state": "ready",
                "detail": "No restore mark is present on this notebook.",
            }
        age = float(mark["age_seconds"] or 0)
        if mark["state"] in ("restoring", "migrating") and age < _running_seconds(settings):
            raise RestoreRunning(
                f"A restore into {slug} is currently running (phase {mark['phase']!r}, "
                f"last progress {int(age)} s ago). Wait for it to finish."
            )
        mark_target = dict(mark.get("target") or {})
        dropped = bool(mark_target.get("dropped", True))
        try:
            applied = await store.journal(conn)
        except Exception:
            applied = None
        tables = await store.dictionary(conn)
        known = {m.version: m for m in migrations.discover(migrations_dir)}
        applied_by_ver = {int(r["version"]): r for r in (applied or [])}
        # A failed final migration has already loaded and verified the archive. The
        # journal checks below still require every migration to have completed.
        finished_loading = mark["state"] == "migrating" or (
            mark["state"] == "failed" and mark.get("phase") == "migrating"
        )
        if dropped and not finished_loading:
            raise RestoreIncomplete(
                f"Cannot clear the restore mark on {slug}: the restore stopped in phase "
                f"{mark.get('phase')!r} after schema objects were dropped ({len(tables)} tables "
                "present). Run `glm archive import` again with the archive to finish the restore."
            )
        if set(known) != set(applied_by_ver) or "NOTEBOOK" not in tables:
            raise RestoreIncomplete(
                f"Cannot clear the restore mark on {slug}: the schema is incomplete "
                f"({len(applied_by_ver)}/{len(known)} migrations, {len(tables)} tables). "
                "Run `glm archive import` again to finish the restore."
            )
        for ver, mig in known.items():
            row = applied_by_ver[ver]
            if row["name"] != mig.name or (
                row["checksum"] != mig.checksum and row["checksum"] != SENTINEL
            ):
                raise RestoreIncomplete(
                    f"Cannot clear the restore mark on {slug}: migration {mig.name} checksum "
                    "does not match. Run `glm archive import` again to finish the restore."
                )
        book = await store.notebook_row(conn)
        if book is None:
            raise RestoreIncomplete(
                f"Cannot clear the restore mark on {slug}: the notebook metadata row is missing. "
                "Run `glm archive import` again to finish the restore."
            )
        async with transaction(conn):
            for ver, mig in known.items():
                if applied_by_ver[ver]["checksum"] == SENTINEL:
                    await store.journal_set_checksum(conn, ver, mig.checksum)
            deleted = await store.clear_mark(
                conn, restore_id=mark["restore_id"], completed=finished_loading
            )
            if deleted == 0:
                raise RestoreRunning("Another restore took ownership of this notebook")
        registry.invalidate(slug)
        return {
            "slug": slug,
            "cleared": True,
            "previous_state": mark["state"],
            "previous_phase": mark.get("phase"),
            "notebook": book,
            "tables": len(tables),
        }


async def _rebuild(
    conn: Connection,
    *,
    registry: DatabaseRegistry,
    slug: str,
    path: Path,
    snapshot: BinaryIO,
    passphrase: str | None,
    with_credentials: bool,
    archive: dict[str, Any],
    versions: set[int],
    target: dict[str, Any],
    verify: bool,
    actor: str,
    restore_id: str,
    settings: ArchiveSettings,
    migrations_dir: Path | None,
    beat: _Beat,
    calls: store.Calls,
    marked_at: float,
    after_table: AfterTable | None,
    timings: dict[str, float],
    total_bytes: int,
) -> dict[str, Any]:
    step = time.monotonic()
    await beat(force=True, phase="preparing")
    settle = settings.settle_seconds
    if settle is None:
        settle = registry.settings.readiness_ttl + 1
    remaining = settle - (time.monotonic() - marked_at)
    if remaining > 0:
        await beat(force=True, phase="settling")
        await asyncio.sleep(remaining)
    if not target.get("dropped"):
        await store.require_quiet_target(conn, list(target["schema"]))
    target["dropped"] = True
    updated = await store.update_mark(conn, restore_id=restore_id, target=target)
    if updated == 0:
        await conn.rollback()
        raise RestoreRunning("Another restore took ownership of this notebook")
    await conn.commit()
    calls.statements += 1
    calls.commits += 1
    await store.drop_schema(conn, calls, beat=lambda: beat(phase="preparing"))
    await beat(phase="preparing")
    applied = await migrations.migrate(conn, migrations_dir, versions=versions)
    calls.statements += 3 * len(applied) + 2
    newest = max(versions)
    await store.journal_set_checksum(conn, newest, SENTINEL)
    await conn.commit()
    await beat(force=True, phase="preparing")
    timings["prepare"] = time.monotonic() - step

    # -- what to load -----------------------------------------------------------------------
    step = time.monotonic()
    planned = {t["name"]: t for t in archive["tables"]}
    order = [t["name"] for t in archive["tables"]]
    archive_sets = archive.get("embedding_sets", [])
    archive_active = next((s for s in archive_sets if s.get("active")), None)
    wanted = target.get("embedding")
    vectors_match = bool(
        archive_active
        and wanted
        and (archive_active["provider"], archive_active["model"], int(archive_active["dims"]))
        == (wanted["provider"], wanted["model"], int(wanted["dims"]))
        and _model_params(archive_active.get("params")) == _model_params(wanted.get("params"))
        and (
            wanted["provider"] != "oracle_onnx"
            or (
                archive_active.get("model_sha256") is not None
                and archive_active["model_sha256"] == wanted.get("model_sha256")
            )
        )
    )
    if vectors_match:
        for item in archive_sets:
            name = identifier(item["table_name"])
            if name in planned and not await store.has_table(conn, name):
                await store.create_vector_table(conn, name, int(item["dims"]))
                calls.statements += 2
    tables = await store.dictionary(conn)
    calls.statements += 3
    archive_vec_names = {identifier(str(s["table_name"])) for s in archive_sets}
    planned_at_version = {
        t.name: t
        for t in catalog.plan(tables, vector_tables=archive_vec_names, without_credentials=False)
    }
    planned_no_cred = {
        t.name: t
        for t in catalog.plan(tables, vector_tables=archive_vec_names, without_credentials=True)
    }
    cred_table_reasons = {name: t.omitted for name, t in planned_no_cred.items() if t.omitted}
    cred_table_reasons.update(target.get("credential_tables") or {})
    contents = archive.get("contents", {})
    skipped: dict[str, str] = {}
    for name, table in planned.items():
        if not with_credentials and name in cred_table_reasons:
            skipped[name] = str(cred_table_reasons[name])
        elif (
            with_credentials
            and name in cred_table_reasons
            and int(contents.get(name, {}).get("rows", 0)) == 0
            and table.get("omitted")
        ):
            skipped[name] = str(cred_table_reasons[name])
        elif not vectors_match and (name in archive_vec_names or name == "EMBEDDING_SETS"):
            skipped[name] = "embedding model differs; passages are re-embedded"
    load = [name for name in order if name not in skipped]
    for name in load:
        _check_columns(planned[name], planned_at_version.get(name))
    seeded = await store.first_rows(conn, load)
    calls.statements += await store.delete_from_tables(
        conn, [name for name, count in seeded.items() if count]
    )
    deferred = catalog.deferred_constraints(load, tables)
    calls.statements += await store.set_triggers(conn, load, False)
    for table, constraint in deferred:
        await store.set_constraint(conn, table, constraint, False)
        calls.statements += 1
    identities = [
        (name, c.name, c.identity)
        for name in load
        for c in planned_at_version[name].columns
        if c.identity
    ]
    for table, column, kind in identities:
        if kind == "ALWAYS":
            await store.identity_always(conn, table, column, restore=False)
            calls.statements += 1
    await conn.commit()

    # -- load -------------------------------------------------------------------------------
    rows_total = sum(contents.get(n, {}).get("rows", 0) for n in load)
    rows_done = 0
    tables_done = 0
    loaded: dict[str, int] = {}
    cred_rows_loaded = 0
    cred_rows_left_out = sum(
        int(contents.get(name, {}).get("rows", 0)) for name in cred_table_reasons if name in skipped
    )
    cred_values_loaded = 0
    cred_values_left_out = 0
    redacted_expected: dict[str, dict[str, Any]] = {}
    snapshot.seek(0)
    with nullcontext(snapshot) as file:
        reader = await protected(asyncio.to_thread(_open_reader, file, passphrase, settings))
        for info in reader.tables():
            if info.name not in load:
                for values in reader.rows():
                    for value in values:
                        if value is STREAMED:
                            for _ in reader.lob():
                                await asyncio.sleep(0)
                    await asyncio.sleep(0)
                continue
            target_plan_table = planned_at_version[info.name]
            cred_col_names = target_plan_table.redacted | set(
                (target.get("credential_columns") or {}).get(info.name, [])
            )
            cred_col_indices = {
                i for i, c in enumerate(info.columns) if c["name"] in cred_col_names
            }
            redact_cols = bool(cred_col_indices) and not with_credentials
            redacted_sum = TableSum() if redact_cols else None
            columns = [(c["name"], c["kind"]) for c in info.columns]
            loader = store.TableLoader(
                conn,
                info.name,
                columns,
                batch_rows=settings.batch_rows,
                batch_bytes=settings.batch_bytes,
                calls=calls,
            )
            kinds = info.kinds
            await beat(
                phase="loading",
                table=info.name.lower(),
                tables_done=tables_done,
                tables_total=len(load),
                rows_done=rows_done,
                rows_total=rows_total,
                bytes_done=reader.bytes_read,
                bytes_total=total_bytes,
            )
            for values in reader.rows():
                if cred_col_indices:
                    for idx in cred_col_indices:
                        if values[idx] is not None:
                            if with_credentials:
                                cred_values_loaded += 1
                            else:
                                cred_values_left_out += 1
                bound = [
                    None if (redact_cols and i in cred_col_indices) else _bind(kind, value)
                    for i, (kind, value) in enumerate(zip(kinds, values, strict=True))
                ]
                row_digest = RowDigest() if redacted_sum is not None else None
                if row_digest is not None:
                    for i, (kind, val) in enumerate(zip(kinds, values, strict=True)):
                        if i in cred_col_indices:
                            row_digest.value(kind, None)
                        elif val is STREAMED:
                            row_digest.streamed()
                        else:
                            row_digest.value(kind, val)
                if any(v is store.STREAM for v in bound):
                    locators = await loader.add_streamed(bound)
                    loc_iter = iter(locators)
                    for index, val in enumerate(values):
                        if val is not STREAMED:
                            continue
                        if redact_cols and index in cred_col_indices:
                            for _ in reader.lob():
                                pass
                        else:
                            lob = next(loc_iter)
                            cur_done = rows_done + loader.rows
                            if row_digest is not None:
                                row_digest.lob_start()

                                def _chunks(rd: RowDigest = row_digest) -> Iterator[bytes]:
                                    for chunk in reader.lob():
                                        rd.lob_part(chunk)
                                        yield chunk

                                await loader.write_lob(
                                    lob,
                                    kinds[index],
                                    _chunks(),
                                    beat=lambda cd=cur_done: beat(
                                        rows_done=cd,
                                        bytes_done=reader.bytes_read,
                                    ),
                                )
                                row_digest.lob_end()
                            else:
                                await loader.write_lob(
                                    lob,
                                    kinds[index],
                                    reader.lob(),
                                    beat=lambda cd=cur_done: beat(
                                        rows_done=cd,
                                        bytes_done=reader.bytes_read,
                                    ),
                                )
                    if row_digest is not None and redacted_sum is not None:
                        redacted_sum.add(row_digest.digest())
                    await conn.commit()
                    calls.commits += 1
                else:
                    if redact_cols:
                        for index, val in enumerate(values):
                            if val is STREAMED and index in cred_col_indices:
                                for _ in reader.lob():
                                    pass
                    if row_digest is not None and redacted_sum is not None:
                        redacted_sum.add(row_digest.digest())
                    pending = loader.pending_rows
                    await loader.add(bound)
                    if loader.pending_rows >= pending + 1:
                        continue
                await beat(
                    rows_done=rows_done + loader.rows,
                    bytes_done=reader.bytes_read,
                )
            # Progress uses another session: never commit an unfinished LOB for a heartbeat.
            await loader.flush()
            rows_done += loader.rows
            loaded[info.name] = loader.rows
            if info.name in cred_table_reasons:
                cred_rows_loaded += loader.rows
            if redacted_sum is not None:
                redacted_expected[info.name] = redacted_sum.summary()
            tables_done += 1
            await beat(
                force=True,
                table=info.name.lower(),
                tables_done=tables_done,
                rows_done=rows_done,
                bytes_done=reader.bytes_read,
            )
            if after_table is not None:
                outcome = after_table(info.name, tables_done)
                if outcome is not None:
                    await outcome
    timings["load"] = time.monotonic() - step

    # -- constraints, triggers, identities, indexes -----------------------------------------
    step = time.monotonic()
    await beat(force=True, phase="checking")
    for table, constraint in deferred:
        await store.set_constraint(conn, table, constraint, True)
        calls.statements += 1
        await beat(phase="checking")
    calls.statements += await store.set_triggers(conn, load, True)
    for table, column, kind in identities:
        if kind == "ALWAYS":
            await store.identity_always(conn, table, column, restore=True)
        else:
            await store.identity_resync(conn, table, column)
        calls.statements += 1
        await beat(phase="checking")
    active_table = (
        identifier(archive_active["table_name"]) if vectors_match and archive_active else None
    )
    if conn.transaction_in_progress:
        await conn.commit()
        calls.commits += 1
    await beat(phase="checking")
    search = await store.search_checks(conn, active_table)
    await beat(phase="checking")
    calls.statements += 4
    timings["check"] = time.monotonic() - step

    # -- verification -----------------------------------------------------------------------
    step = time.monotonic()
    verification = None
    if verify:
        await beat(force=True, phase="verifying", table=None)
        verification = await _verify_tables(
            conn, archive, load, skipped, settings, calls, beat, redacted_expected
        )
        timings["verify"] = time.monotonic() - step
        if not verification["ok"]:
            bad = [t["table"] for t in verification["tables"] if not t["ok"]]
            raise VerificationFailed(
                f"The restored notebook does not match the archive in {', '.join(bad)}. "
                "The notebook stays marked incomplete; run the import again, and if this "
                "repeats keep the archive and report it."
            )
    failed_search = [k for k in ("text_index", "vector_index") if search.get(k) is False]
    if failed_search:
        logger.error("Restore search check failed: %s", store.search_failure_detail(search))
        raise RestoreFailed(
            f"After loading, the {' and '.join(failed_search)} could not find a known passage"
            ". The notebook stays marked incomplete; run the import again."
        )

    # -- finish -----------------------------------------------------------------------------
    step = time.monotonic()
    await beat(force=True, phase="finishing")
    if vectors_match:
        # A snapshot taken mid-rebuild can match the model but lack current vectors.
        assert archive_active is not None
        needs_rebuild = await ingestion.has_missing_embeddings(conn, archive_active["id"])
        calls.statements += 2  # Look up the set and probe for one missing passage.
    else:
        needs_rebuild = True
        await _replace_embedding(conn, target, calls)
        if "KNOWLEDGE_GAPS" in loaded:
            active = await vectors.active(conn)
            embedder = for_set(registry, slug, active)
            after = None
            while gaps := await learn_content.gap_page(conn, after, 32):
                await beat(phase="finishing")
                gap_vectors = [await embedder.embed_query(gap["question"][:400]) for gap in gaps]
                async with transaction(conn):
                    await learn_content.replace_gap_embeddings(
                        conn, active, [gap["id"] for gap in gaps], gap_vectors
                    )
                after = gaps[-1]["id"]
    plan_tables = catalog.plan(tables, vector_tables=set(), without_credentials=False)
    clear = [
        (t.name, c.name) for t in plan_tables if t.name in loaded for c in t.columns if c.clear
    ]
    credentials_summary = {
        "with_credentials": with_credentials,
        "rows_loaded": cred_rows_loaded,
        "rows_left_out": cred_rows_left_out,
        "values_loaded": cred_values_loaded,
        "values_left_out": cred_values_left_out,
    }
    effective_without_cred = not with_credentials or (
        cred_rows_loaded == 0 and cred_values_loaded == 0
    )
    async with transaction(conn):
        await archive_links.record(conn, archive.get("notebook", {}))
        cleared = await store.clear_columns(conn, clear)
        # Only a destination rebuild may switch sets or own the rebuild dedupe key.
        superseded_reembeds = await store.supersede_reembed_jobs(conn)
        calls.statements += 1
        requeued = await store.requeue_running_jobs(
            conn, "Interrupted by the archive snapshot; queued again after the restore"
        )
        interrupted = await store.interrupt_streaming_messages(conn)
        if effective_without_cred:
            # Older archives still carry channel jobs that point at rows left out.
            await store.delete_channel_jobs(conn)
        calls.statements += len(clear) + 3 + (1 if effective_without_cred else 0)
        reembed_job = None
        if needs_rebuild:
            active = await vectors.active(conn)
            job = await jobs.enqueue(
                conn,
                "notebook.reembed",
                {"embedding": active.provider},
                dedupe_key="notebook.reembed",
                created_by=actor,
            )
            if job.kind != "notebook.reembed" or job.payload.get("embedding") != active.provider:
                raise RestoreFailed("Could not schedule the destination embedding rebuild.")
            reembed_job = job.id
            calls.statements += 4
        await audit.append(
            conn,
            actor,
            "notebook.restored",
            target_kind="notebook",
            target_id=archive.get("notebook", {}).get("id"),
            detail={
                "restore_id": restore_id,
                "archive": {
                    "file": path.name,
                    "created_at": archive.get("created_at"),
                    "notebook_title": archive.get("notebook", {}).get("title"),
                    "snapshot": archive.get("snapshot"),
                    "software": archive.get("software"),
                    "schema_version": archive.get("schema_version"),
                    "without_credentials": effective_without_cred,
                    "encrypted": archive.get("encrypted", False),
                },
                "with_credentials": with_credentials,
                "credentials": credentials_summary,
                "verified": None if verification is None else verification["ok"],
                "replaced": target.get("replaced"),
                "reembed_job": reembed_job,
                "superseded_reembed_jobs": superseded_reembeds,
            },
        )
        calls.statements += 2
        newest = max(versions)
        real = next(m for m in migrations.discover(migrations_dir) if m.version == newest)
        await store.journal_set_checksum(conn, newest, real.checksum)
        forward = [
            m.version for m in migrations.discover(migrations_dir) if m.version not in versions
        ]
        if forward:
            updated = await store.update_mark(
                conn, restore_id=restore_id, state="migrating", phase="migrating"
            )
            if updated == 0:
                raise RestoreRunning("Another restore took ownership of this notebook")
        else:
            await beat.finish()
            deleted = await store.clear_mark(conn, restore_id=restore_id, completed=True)
            if deleted == 0:
                raise RestoreRunning("Another restore took ownership of this notebook")
        calls.statements += 2
    calls.commits += 1
    upgraded: list[int] = []
    if forward:
        upgraded = await migrations.migrate(conn, migrations_dir)
        calls.statements += 3 * len(upgraded) + 2
        async with transaction(conn):
            await beat.finish()
            deleted = await store.clear_mark(conn, restore_id=restore_id, completed=True)
            if deleted == 0:
                raise RestoreRunning("Another restore took ownership of this notebook")
        calls.commits += 1
    timings["finish"] = time.monotonic() - step
    await beat_done(beat)
    return {
        "tables": {name.lower(): {"rows": count} for name, count in loaded.items()},
        "skipped": {name.lower(): why for name, why in skipped.items()},
        "rows": sum(loaded.values()),
        "with_credentials": with_credentials,
        "credentials": credentials_summary,
        "verification": verification,
        "search": search,
        "reembedding": {"job_id": reembed_job} if reembed_job else None,
        "moment": {"cleared": cleared, "requeued_jobs": requeued, "interrupted": interrupted},
        "migrations_applied_after_load": upgraded,
    }


async def beat_done(beat: _Beat) -> None:
    beat.state.update({"phase": "done"})
    beat.progress(dict(beat.state))


def _model_params(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if params is None:
        return None  # Old archives without model identity are conservatively re-embedded.
    return {k: v for k, v in params.items() if k not in {"reembed_job", "previous_set"}}


def _check_columns(table: dict[str, Any], found: catalog.PlanTable | None) -> None:
    if found is None:
        raise SchemaMismatch(
            f"Table {table['name']} is in the archive but not in this notebook's schema after "
            "its migrations; it was not created by a migration or an embedding set."
        )
    have = {c.name: c.kind for c in found.columns}
    for column in table["columns"]:
        if have.get(column["name"]) != column["kind"]:
            raise SchemaMismatch(
                f"Column {table['name']}.{column['name']} differs between the archive and this "
                "notebook's schema."
            )


def _bind(kind: str, value: Any) -> Any:
    if value is STREAMED:
        return store.STREAM
    if value is None:
        return None
    if kind in ("clob", "blob") and len(value) == 0:
        return store.EMPTY
    if kind == "json":
        parsed = parse_json(value)
        return store.JSON_NULL if parsed is None else parsed
    return value


async def _replace_embedding(conn: Connection, target: dict[str, Any], calls: store.Calls) -> None:
    """The archive's embedding model differs: start an empty set of the target's model."""
    wanted = target.get("embedding") or {"provider": "oracle_onnx"}
    provider = wanted.get("provider", "oracle_onnx")
    if provider == "oracle_onnx":
        if not await models.present(conn):
            raise RestoreFailed(
                "The target's embedding model is missing; run `glm db init` on it first"
            )
        await vectors.create_set(
            conn,
            "oracle_onnx",
            models.MODEL_NAME,
            384,
            {"document_prefix": "passage: ", "query_prefix": "query: "},
        )
    else:
        await vectors.create_set(conn, "fake", FakeEmbedder.model, 384)
    calls.statements += 4


async def _verify_tables(
    conn: Connection,
    archive: dict[str, Any],
    load: list[str],
    skipped: dict[str, str],
    settings: ArchiveSettings,
    calls: store.Calls,
    beat: _Beat,
    redacted_expected: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    contents = archive.get("contents", {})
    by_name = {t["name"]: t for t in archive["tables"]}
    results = []
    for name in load:
        table = by_name[name]
        expected = (redacted_expected or {}).get(name) or contents.get(
            name, {"rows": 0, "checksum": TableSum().checksum}
        )
        columns = [store.ReadColumn(c["name"], c["kind"]) for c in table["columns"]]
        kinds = [c["kind"] for c in table["columns"]]
        total = TableSum()
        async for values in store.read_table(
            conn,
            name,
            columns,
            scn=None,
            inline_limit=settings.inline_lob_bytes,
            fetch_rows=settings.fetch_rows,
            calls=calls,
        ):
            digest = RowDigest()
            for index, (kind, value) in enumerate(zip(kinds, values, strict=True)):
                if (
                    value is not None
                    and not isinstance(value, (str, bytes))
                    and kind
                    in (
                        "clob",
                        "blob",
                    )
                ):
                    digest.streamed()
                    digest.lob_start()
                    async for chunk in store.lob_chunks(
                        value, kinds[index], settings.chunk_bytes, calls
                    ):
                        digest.lob_part(chunk)
                        await beat(table=name.lower(), rows_done=total.rows)
                    digest.lob_end()
                else:
                    digest.value(kind, value)
            total.add(digest.digest())
            if total.rows % 2000 == 0:
                await beat(table=name.lower(), rows_done=total.rows)
        await beat(table=name.lower(), rows_done=total.rows)
        ok = total.rows == expected["rows"] and total.checksum == expected["checksum"]
        detail = None
        if not ok:
            detail = (
                f"expected {expected['rows']} rows, found {total.rows}"
                if total.rows != expected["rows"]
                else "content checksum differs"
            )
        results.append({"table": name.lower(), "rows": total.rows, "ok": ok, "detail": detail})
    for name, why in skipped.items():
        results.append(
            {"table": name.lower(), "rows": 0, "ok": True, "detail": f"not restored: {why}"}
        )
    return {"ok": all(r["ok"] for r in results), "tables": results}
