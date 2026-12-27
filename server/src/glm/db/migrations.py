"""Additive migrations with per-statement recovery; run under exclusive operator control.

Use a line containing ``-- statement`` between statements. SQL trailing semicolons
are removed; BEGIN/DECLARE/CREATE ... TRIGGER blocks retain theirs. Never use '/'.
After failure, completed statements cannot change, but the failed suffix can be fixed.
DDL commits implicitly; migration entry points must use a dedicated connection.
"""

import hashlib
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from glm.archive.errors import MigrationRunning
from glm.db import events
from glm.db.sql import Connection, error_code, execute, identifier, one, rows, transaction
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings

ALREADY_EXISTS_CODES = {955, 1408, 1430, 2260, 2261, 2264, 2275}
DDL_LOCK_SECONDS = 30
LOCK_BUSY_CODES = {54, 60, 4021}
MIGRATION_RUNNING = "Another migration is already running on this notebook; try again later"


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    statements: list[str]


def default_directory() -> Path:
    source = Path(__file__).resolve().parents[3] / "migrations"
    return source if source.is_dir() else Path(__file__).resolve().parents[1] / "migrations"


def discover(directory: Path | None = None) -> list[Migration]:
    result: list[Migration] = []
    for path in (directory or default_directory()).glob("[0-9]*_*.sql"):
        content = path.read_text()
        statements: list[str] = []
        for part in re.split(r"(?m)^-- statement\s*$", content):
            # Only whole-line comments are removed; SQL strings remain untouched.
            sql = re.sub(r"(?m)^\s*--[^\n]*(?:\n|$)", "", part).strip()
            if not sql:
                continue
            if not re.match(
                r"(?is)^(begin|declare|create\s+(or\s+replace\s+)?(trigger|procedure|function|package))\b",
                sql,
            ):
                sql = sql.removesuffix(";")
            statements.append(sql)
        result.append(
            Migration(
                int(path.name.split("_")[0]),
                path.name,
                hashlib.sha256(content.encode()).hexdigest(),
                statements,
            )
        )
    result.sort(key=lambda m: m.version)
    if len({m.version for m in result}) != len(result):
        raise ValueError("Duplicate migration version")
    return result


async def _create_journal(conn: Connection) -> None:
    for name, sql in (
        (
            "SCHEMA_MIGRATIONS",
            """create table schema_migrations (version number(10) primary key,
            name varchar2(255) not null, checksum char(64) not null,
            applied_at timestamp with time zone default systimestamp not null)""",
        ),
        (
            "SCHEMA_MIGRATION_STEPS",
            """create table schema_migration_steps (version number(10) not null,
            step number(10) not null, checksum char(64) not null,
            primary key(version,step))""",
        ),
    ):
        if await one(conn, "select 1 from user_tables where table_name=:n", {"n": name}):
            continue
        try:
            await execute(conn, sql)
        except Exception as exc:
            if error_code(exc) in LOCK_BUSY_CODES:
                raise MigrationRunning(MIGRATION_RUNNING) from exc
            if error_code(exc) != 955:
                raise


_SENTINEL_INSERT = "insert into schema_migration_steps(version,step,checksum) values(0,0,:c)"
_SENTINEL_LOCK = (
    "select step from schema_migration_steps where version=0 and step=0 for update nowait"
)
type Admission = Callable[[Connection], Awaitable[None]]


@asynccontextmanager
async def _lock(conn: Connection, lock_conn: Connection | None, enter: Admission | None):
    """Keep the sentinel across DDL commits and rollbacks to the fence savepoint."""
    if lock_conn is None:
        yield
        return
    cast(Any, lock_conn)._archive_checking = True
    previous = getattr(conn, "_archive_maintenance", False)
    try:
        if await one(lock_conn, _SENTINEL_LOCK) is None:
            try:
                async with transaction(lock_conn):
                    await execute(lock_conn, _SENTINEL_INSERT, {"c": "0" * 64})
            except Exception as exc:
                if error_code(exc) != 1:
                    raise
            await one(lock_conn, _SENTINEL_LOCK)
        if enter is not None:
            await execute(lock_conn, "savepoint before_fence")
            await enter(lock_conn)
        cast(Any, conn)._archive_maintenance = True
        yield
    except Exception as exc:
        if error_code(exc) in LOCK_BUSY_CODES:
            raise MigrationRunning(MIGRATION_RUNNING) from exc
        raise
    finally:
        cast(Any, conn)._archive_maintenance = previous
        if (
            lock_conn.is_healthy()
            and not getattr(lock_conn, "tainted", False)
            and lock_conn.transaction_in_progress
        ):
            await lock_conn.rollback()


async def migrate(
    conn: Connection, directory: Path | None = None, *, versions: set[int] | None = None
) -> list[int]:
    """Apply and invalidate readiness in this process, including partial-failure exits."""
    from glm.archive.fence import migration

    events.publish("schema", events.key(conn))
    opener = getattr(conn, "_open_migration_lock", None) or getattr(conn, "_archive_barrier", None)
    try:
        async with opener() if opener is not None else nullcontext() as lock_conn:
            with call_limit(conn, OpsSettings().migration_call_seconds):
                async with migration(conn) as enter:
                    # Allocate storage during DDL, including initialize's vector table.
                    await execute(conn, "alter session set deferred_segment_creation=false")
                    await execute(conn, f"alter session set ddl_lock_timeout={DDL_LOCK_SECONDS}")
                    try:
                        await _create_journal(conn)
                        async with _lock(conn, lock_conn, enter):
                            return await _apply(conn, directory, versions, lock_conn, enter)
                    finally:
                        if conn.is_healthy() and not getattr(conn, "tainted", False):
                            await execute(conn, "alter session set ddl_lock_timeout=0")
    finally:
        events.publish("schema", events.key(conn))


async def _wait_for_writers(conn: Connection, sql: str) -> None:
    # Online ADD COLUMN can wait for an existing transaction beyond DDL_LOCK_TIMEOUT.
    # Drain writers with a bounded share lock first. DDL's implicit commit releases
    # it, so the DDL timeout still matters. Include the replayable PL/SQL wrappers.
    match = re.search(
        r"(?:^|\bexecute\s+immediate\s+(?:q'\[|'))alter\s+table\s+"
        r"(?:if\s+(?:not\s+)?exists\s+)?([a-z][a-z0-9_]*)\s",
        sql,
        re.I,
    )
    if match:
        table = identifier(match[1])
        try:
            await execute(conn, f"lock table {table} in share mode wait {DDL_LOCK_SECONDS}")
        except Exception as exc:
            if error_code(exc) != 942:  # Let the migration handle an optional missing table.
                raise


async def _apply(
    conn: Connection,
    directory: Path | None,
    versions: set[int] | None,
    lock_conn: Connection | None,
    enter: Admission | None,
) -> list[int]:
    """Apply missing versions in numeric order, including gaps below the current maximum."""
    migrations = [m for m in discover(directory) if versions is None or m.version in versions]
    applied = {r["version"]: r for r in await rows(conn, "select * from schema_migrations")}
    for migration in migrations:
        old = applied.get(migration.version)
        if old and (old["checksum"] != migration.checksum or old["name"] != migration.name):
            raise ValueError(f"Applied migration checksum changed: {migration.name}")
    completed: list[int] = []
    for migration in migrations:
        if migration.version in applied:
            continue
        steps = {
            r["step"]: r["checksum"]
            for r in await rows(
                conn,
                "select step,checksum from schema_migration_steps where version=:v",
                {"v": migration.version},
            )
        }
        if any(step >= len(migration.statements) for step in steps):
            raise ValueError(f"Completed statements removed: {migration.name}")
        first_unrecorded = True
        for index, sql in enumerate(migration.statements):
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if index in steps:
                if steps[index] != checksum:
                    raise ValueError(f"Completed statement changed: {migration.name}:{index}")
                continue
            allow_existing = first_unrecorded
            first_unrecorded = False
            # Oracle commits DDL implicitly. Fence DML, however, holds its own
            # incompatible lock until it commits together with its step record.
            touches_fence = enter is not None and "archive_fence" in sql.lower()
            if touches_fence:
                assert lock_conn is not None
                await execute(lock_conn, "rollback to before_fence")
            async with transaction(conn):
                if enter is not None:
                    await _wait_for_writers(conn, sql)
                    if touches_fence:
                        # A restore could have won the gap after the savepoint rollback.
                        await enter(conn)
                try:
                    await execute(conn, sql)
                except Exception as exc:
                    if not (allow_existing and error_code(exc) in ALREADY_EXISTS_CODES):
                        raise
                if touches_fence:
                    # DML still holds its lock. DDL implicitly released it and
                    # cannot be undone, but must not be journaled after a restore.
                    assert enter is not None
                    await enter(conn)
                await execute(
                    conn,
                    """insert into schema_migration_steps(version,step,checksum)
                    values(:v,:s,:c)""",
                    {"v": migration.version, "s": index, "c": checksum},
                )
            if touches_fence:
                assert enter is not None and lock_conn is not None
                await enter(lock_conn)
        await execute(
            conn,
            """insert into schema_migrations(version,name,checksum)
            values(:v,:n,:c)""",
            {"v": migration.version, "n": migration.name, "c": migration.checksum},
        )
        await conn.commit()
        completed.append(migration.version)
    return completed
