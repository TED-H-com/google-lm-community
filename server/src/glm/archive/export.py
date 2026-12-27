"""Export: stream a consistent snapshot of one notebook database as an archive.

Consistency: one committed tick on ``ARCHIVE_CLOCK`` yields an SCN; every table is then read with
a flashback query ``AS OF SCN`` that SCN. No transaction stays open (rule 3), the reads can take as
long as they need, and every table reflects the same moment while the worker and API keep
writing. Oracle can spuriously refuse a first flashback execute (ORA-01466); bounded retries
use the same SCN. If the snapshot remains unreadable, acquisition retakes it before delivery;
a lost snapshot during delivery fails with ``SnapshotTooOld`` and produces no archive.
"""

import asyncio
import os
import secrets
import time
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

import oracledb

from glm.archive import catalog
from glm.archive.codec import STREAMED
from glm.archive.container import FORMAT, FORMAT_VERSION, ArchiveWriter
from glm.archive.crypto import KdfCost
from glm.archive.errors import NotPrepared, RestoreIncomplete, SnapshotTooOld
from glm.archive.settings import ArchiveSettings
from glm.asyncio_tools import protected
from glm.db import models
from glm.db.migrations import discover
from glm.db.registry import DatabaseRegistry
from glm.db.sql import error_code, identifier, transaction
from glm.dto import new_id
from glm.notes.settings import NotesSettings
from glm.store import archive as store
from glm.store import audit

Progress = Callable[[dict[str, Any]], None]
YIELD_BYTES = 256 * 1024


def _quiet(_: dict[str, Any]) -> None:
    return None


def software_version() -> str:
    try:
        return metadata.version("google-lm")
    except metadata.PackageNotFoundError:
        return "unknown"


def utc(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def kdf_cost(settings: ArchiveSettings) -> KdfCost:
    return KdfCost(settings.kdf_memory_kib, settings.kdf_iterations, settings.kdf_lanes)


async def _check_source(conn: Any, migrations_dir: Path | None) -> list[dict[str, Any]]:
    mark = await store.restore_mark(conn)
    if mark is not None:
        raise RestoreIncomplete(
            "This notebook's restore is incomplete; finish it (run the same import again) "
            "before exporting it."
        )
    try:
        applied = await store.journal(conn)
    except oracledb.Error as exc:
        raise NotPrepared("This notebook database is not initialized") from exc
    known = {(m.version, m.name, m.checksum) for m in discover(migrations_dir)}
    have = {(r["version"], r["name"], r["checksum"]) for r in applied}
    if not known <= have:
        raise NotPrepared(
            "This notebook database needs migrations: run `glm db migrate` and export again"
        )
    return applied


async def export_stream(
    registry: DatabaseRegistry,
    slug: str,
    *,
    without_credentials: bool = False,
    passphrase: str | None = None,
    progress: Progress = _quiet,
    actor: str = "user:cli",
    settings: ArchiveSettings | None = None,
    migrations_dir: Path | None = None,
    result: dict[str, Any] | None = None,
    calls: store.Calls | None = None,
) -> AsyncGenerator[bytes, None]:
    """Yield archive bytes; ``result`` (if given) receives a summary when the stream completes."""
    settings = settings or ArchiveSettings()
    calls = calls or store.Calls()
    writer = (
        await asyncio.to_thread(ArchiveWriter, passphrase, kdf_cost(settings))
        if passphrase is not None
        else ArchiveWriter()
    )
    started = time.monotonic()
    completed = False
    failed = False
    audited = False
    rows_done = 0
    scn: int | None = None
    audit_detail: dict[str, Any] = {
        "export_id": new_id(),
        "without_credentials": without_credentials,
        "encrypted": writer.encrypted,
    }
    try:
        async with store.session(registry, slug, call_timeout=settings.call_timeout) as conn:
            try:
                await _check_source(conn, migrations_dir)
                progress({"phase": "snapshot"})
                # Include the journal and header counts in snapshot acquisition. They
                # can hit ORA-01466 too, even after the application tables passed their
                # probes. Nothing has been delivered yet, so retaking the SCN is safe.
                try:
                    with store.count_flashback_calls(calls):
                        async with asyncio.timeout(60):
                            while True:
                                try:
                                    scn, scn_time, sets, planned = await _snapshot(
                                        conn, without_credentials, calls
                                    )
                                    book = await store.notebook_row(conn, scn)
                                    if book is None:
                                        raise NotPrepared(
                                            "This notebook database is not initialized"
                                        )
                                    history = await store.journal(conn, scn)
                                    loaded = [t for t in planned if not t.omitted]
                                    job_where = (
                                        {
                                            "JOBS": (
                                                store.CHANNEL_JOB_KEEP,
                                                store.CHANNEL_JOB_BINDS,
                                            )
                                        }
                                        if without_credentials
                                        else None
                                    )
                                    totals = await store.count_rows(
                                        conn, [t.name for t in loaded], scn, where=job_where
                                    )
                                    break
                                except oracledb.Error as exc:
                                    if error_code(exc) != 1466:
                                        raise
                                    await asyncio.sleep(0.5)
                except TimeoutError as exc:
                    raise SnapshotTooOld(
                        "The notebook schema did not settle within 60 seconds. "
                        "Run the export again after migrations have finished."
                    ) from exc
                header = {
                    "format": FORMAT,
                    "format_version": FORMAT_VERSION,
                    "created_at": utc(datetime.now(UTC)),
                    "software": {"name": "google-lm", "version": software_version()},
                    "notebook": {
                        "id": book["id"],
                        "title": book["title"],
                        "created_at": utc(book["created_at"]),
                        "slug": slug,
                        "public_url": NotesSettings().public_url.rstrip("/"),
                    },
                    "snapshot": {"scn": scn, "at": utc(scn_time)},
                    "migrations": history,
                    "schema_version": max((m["version"] for m in history), default=0),
                    "embedding_sets": [
                        {
                            "id": s["id"],
                            "provider": s["provider"],
                            "model": s["model"],
                            "dims": s["dims"],
                            "params": s["params"],
                            "model_sha256": models.MODEL_SHA256
                            if s["provider"] == "oracle_onnx" and s["model"] == models.MODEL_NAME
                            else None,
                            "table_name": s["table_name"],
                            "active": bool(s["is_active"]),
                        }
                        for s in sets
                    ],
                    "without_credentials": without_credentials,
                    "tables": [t.manifest(without_credentials) for t in planned],
                    "rows_total": sum(totals.values()),
                }
                writer.header(header)
                # Durable intent precedes delivery, including a later process kill.
                async with transaction(conn):
                    await audit.append(
                        conn,
                        actor,
                        "archive.export_started",
                        target_kind="notebook",
                        detail={**audit_detail, "snapshot_scn": scn},
                    )
                audited = True
                rows_done = 0
                rows_total = sum(totals.values())
                # A row that stays must not name a channel job this export leaves out.
                # The value is nulled in the snapshot stream, so the manifest checksum
                # is the checksum of the rows the archive actually holds.
                omitted_job_ids: set[str] = set()
                job_fk_columns: dict[str, set[str]] = {}
                if without_credentials:
                    assert scn is not None
                    omitted_job_ids = await store.channel_job_ids(conn, scn)
                    for table_name, column_name in await store.nullable_job_fk_columns(conn):
                        job_fk_columns.setdefault(table_name, set()).add(column_name)
                for index, table in enumerate(planned):
                    kinds = [c.kind for c in table.columns]
                    writer.begin_table(table.name, kinds)
                    count = 0
                    if not table.omitted:
                        columns = [
                            store.ReadColumn(
                                c.name, c.kind, redacted=without_credentials and c.credential
                            )
                            for c in table.columns
                        ]
                        where = where_binds = None
                        if without_credentials and table.name == "JOBS":
                            where, where_binds = store.CHANNEL_JOB_KEEP, store.CHANNEL_JOB_BINDS
                        fk_columns = job_fk_columns.get(table.name, ())
                        fk_indexes = [
                            column_at
                            for column_at, column in enumerate(table.columns)
                            if column.name in fk_columns
                        ]
                        async for values in store.read_table(
                            conn,
                            table.name,
                            columns,
                            scn=scn,
                            inline_limit=settings.inline_lob_bytes,
                            fetch_rows=settings.fetch_rows,
                            calls=calls,
                            where=where,
                            where_binds=where_binds,
                        ):
                            lobs = [
                                (i, v)
                                for i, v in enumerate(values)
                                if isinstance(v, oracledb.AsyncLOB)
                            ]
                            for i, _ in lobs:
                                values[i] = STREAMED
                            for column_at in fk_indexes:
                                value = values[column_at]
                                if value is not None and str(value) in omitted_job_ids:
                                    values[column_at] = None
                            writer.row(values)
                            for i, lob in lobs:
                                async for chunk in store.lob_chunks(
                                    lob, kinds[i], settings.chunk_bytes, calls
                                ):
                                    writer.lob_chunk(chunk)
                                    if writer.pending >= YIELD_BYTES:
                                        yield writer.take()
                                writer.lob_end()
                            count += 1
                            if writer.pending >= YIELD_BYTES:
                                yield writer.take()
                                progress(
                                    {
                                        "phase": "tables",
                                        "table": table.name,
                                        "tables_done": index,
                                        "tables_total": len(planned),
                                        "rows_done": rows_done + count,
                                        "rows_total": rows_total,
                                        "bytes": writer.size,
                                    }
                                )
                    writer.end_table()
                    rows_done += count
                    progress(
                        {
                            "phase": "tables",
                            "table": table.name,
                            "tables_done": index + 1,
                            "tables_total": len(planned),
                            "rows_done": rows_done,
                            "rows_total": rows_total,
                            "bytes": writer.size + writer.pending,
                        }
                    )
                writer.finish({"finished_at": utc(datetime.now(UTC)), "rows": rows_done})
                yield writer.take()
                summary = {
                    "notebook": header["notebook"],
                    "snapshot": header["snapshot"],
                    "schema_version": header["schema_version"],
                    "tables": len(planned),
                    "rows": rows_done,
                    "bytes": writer.size,
                    "encrypted": writer.encrypted,
                    "without_credentials": without_credentials,
                    "seconds": round(time.monotonic() - started, 3),
                    "calls": calls.as_dict(),
                }
                if result is not None:
                    result.update(summary)
                audit_detail.update(
                    {
                        "rows": rows_done,
                        "bytes": writer.size,
                        "snapshot_scn": scn,
                        "outcome": "ok",
                    }
                )
                completed = True
            except Exception as exc:
                failed = True
                audit_detail.update(
                    {
                        "rows": rows_done,
                        "bytes": writer.size,
                        "snapshot_scn": scn,
                        "outcome": "failed",
                    }
                )
                audit_detail["error"] = getattr(exc, "code", type(exc).__name__)
                if store.snapshot_lost(exc):
                    raise SnapshotTooOld(
                        "The database can no longer show the notebook as it was when the export "
                        f"started ({str(exc).splitlines()[0]}). No archive was produced. Run the "
                        "export again, at a quieter time if the notebook is busy."
                    ) from exc
                raise
    finally:
        if audited:
            audit_detail.update(
                {
                    "rows": rows_done,
                    "bytes": writer.size,
                    "snapshot_scn": scn,
                    "outcome": "ok" if completed else "failed" if failed else "interrupted",
                    "calls": calls.as_dict(),
                }
            )
            await protected(_audit_finished(registry, slug, actor, audit_detail, completed))


async def _snapshot(
    conn: Any, without_credentials: bool, calls: store.Calls
) -> tuple[int, Any, list[dict[str, Any]], list[catalog.PlanTable]]:
    """A snapshot SCN and dictionary at which every table is readable; retaken while refused."""
    for _ in range(20):
        before = await store.dictionary(conn)
        scn, at = await store.snapshot(conn)
        calls.statements += 9
        tables = await store.dictionary(conn)
        if before != tables:
            continue
        try:
            sets = await store.embedding_sets(conn, scn)
        except oracledb.Error as exc:
            if store.snapshot_lost(exc):
                await asyncio.sleep(1)
                continue
            raise
        vector_tables = {identifier(s["table_name"]) for s in sets}
        if not vector_tables <= tables.keys():
            await asyncio.sleep(1)
            continue
        planned = catalog.plan(
            tables,
            vector_tables=vector_tables,
            without_credentials=without_credentials,
        )
        probe = [
            (t.name, [store.ReadColumn(c.name, c.kind) for c in t.columns])
            for t in planned
            if not t.omitted
        ]
        if await store.readable_as_of(conn, probe, scn, calls):
            return scn, at, sets, planned
        await asyncio.sleep(1)
    raise SnapshotTooOld(
        "The notebook schema kept changing while the export acquired a snapshot. "
        "Run the export again after migrations or re-embedding have finished."
    )


async def _audit_finished(
    registry: DatabaseRegistry, slug: str, actor: str, detail: dict[str, Any], completed: bool
) -> None:
    try:
        async with asyncio.timeout(10), registry.connection(slug) as conn, transaction(conn):
            await audit.append(
                conn,
                actor,
                "archive.exported" if completed else "archive.export_failed",
                target_kind="notebook",
                detail=detail,
            )
    except Exception:
        pass


def partial_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.partial")


async def export_file(
    registry: DatabaseRegistry,
    slug: str,
    path: Path,
    *,
    without_credentials: bool = False,
    passphrase: str | None = None,
    progress: Progress = _quiet,
    actor: str = "user:cli",
    verify: bool = True,
    overwrite: bool = False,
    numbered: bool = False,
    settings: ArchiveSettings | None = None,
    migrations_dir: Path | None = None,
    spool_limit: int | None = None,
) -> dict[str, Any]:
    """Write and verify a private temporary file, then publish it at ``path``.

    With ``numbered``, an occupied name gets a numeric suffix at publication.
    """
    result: dict[str, Any] = {}
    temporary = partial_path(path)
    try:
        with os.fdopen(
            os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as file:
            async for data in export_stream(
                registry,
                slug,
                without_credentials=without_credentials,
                passphrase=passphrase,
                progress=progress,
                actor=actor,
                settings=settings,
                migrations_dir=migrations_dir,
                result=result,
            ):
                if spool_limit is None:
                    await protected(asyncio.to_thread(file.write, data))
                else:
                    from glm.archive.spool import write

                    await protected(asyncio.to_thread(write, path.parent, file, data, spool_limit))
            file.flush()
            os.fsync(file.fileno())
        if verify:
            progress({"phase": "verifying"})
            started = time.monotonic()
            from glm.archive.restore import verify_file

            await protected(
                asyncio.to_thread(verify_file, temporary, passphrase, settings=settings)
            )
            result["verified"] = True
            result["verify_seconds"] = round(time.monotonic() - started, 3)
        if overwrite:
            os.replace(temporary, path)
        else:
            candidate = path
            counter = 0
            while True:
                try:
                    os.link(temporary, candidate)
                except FileExistsError:
                    if not numbered:
                        raise
                    counter += 1
                    candidate = path.with_name(f"{path.stem}-{counter}{path.suffix}")
                else:
                    path = candidate
                    break
        result["path"] = str(path)
        return result
    finally:
        if temporary.exists():
            temporary.unlink()
