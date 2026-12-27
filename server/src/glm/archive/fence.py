"""Carry a notebook incarnation across session-free waits and child tasks.

The registry pins reads to an operation's generation. The guarded driver checks that
same generation under a shared table lock before the first write of a transaction.
Restore takes the exclusive lock to close the gate and advance the generation before
any drop. Its maintenance sessions alone bypass the gate.
"""

import re
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from glm.store import archive_fence as store

_epochs: ContextVar[dict[tuple[str, str], str | None] | None] = ContextVar(
    "archive_epochs", default=None
)
_maintenance: ContextVar[bool] = ContextVar("archive_maintenance", default=False)


def epochs() -> dict[tuple[str, str], str | None]:
    value = _epochs.get()
    if value is None:
        value = {}
        _epochs.set(value)
    return value


@contextmanager
def operation():
    token = _epochs.set({})
    try:
        yield
    finally:
        _epochs.reset(token)


def maintenance[**P, R](function: Callable[P, Awaitable[R]]) -> Callable[P, Coroutine[Any, Any, R]]:
    @wraps(function)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _maintenance.set(True)
        try:
            return await function(*args, **kwargs)
        finally:
            _maintenance.reset(token)
            # Only this caller starts afresh. Already-spawned tasks keep their old map.
            _epochs.set(None)

    return run


def pin(conn: Any, slug: str, current: str | None) -> None:
    conn._archive_slug = slug
    conn._archive_guarded = False
    conn._archive_checking = False
    conn._archive_bound = True
    conn._archive_maintenance = _maintenance.get()
    conn._archive_epoch = epochs().setdefault((conn.dsn, conn.username), current)


def _read_only(sql: str) -> bool:
    # Find the outer verb of a factored query without mistaking words in literals,
    # quoted identifiers or nested queries for SQL commands. Unknown forms stay fenced.
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[()]|[a-z_]\w*", sql)
    words = [token for token in tokens if token[0] not in "'\""]
    # Locking reads write transaction state: admission must precede the row lock.
    # Quoted strings/identifiers were removed above, so literal "for update" stays cheap.
    if any(a == "for" and b == "update" for a, b in zip(words, words[1:], strict=False)):
        return False
    if not words or words[0] not in {"select", "with"}:
        return False
    if words[0] == "select":
        return True
    depth = 0
    for word in words[1:]:
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
        elif depth == 0 and word in {
            "select",
            "insert",
            "update",
            "delete",
            "merge",
            "function",
            "procedure",
        }:
            return word == "select"
    return False


async def before(conn: Any, sql: str) -> None:
    if (
        getattr(conn, "_archive_checking", False)
        or getattr(conn, "_archive_maintenance", False)
        or not getattr(conn, "_archive_bound", False)
    ):
        return
    statement = re.sub(r"/\*.*?\*/|--[^\n]*", "", sql, flags=re.S).strip().lower()
    if re.search(
        r"^(?:update|insert into|delete from|merge into|lock table)\s+"
        r"(?:archive_fence|archive_restore|schema_migrations|schema_migration_steps)\b",
        statement,
    ):
        return  # Archive bookkeeping and the operator migration journal.
    if _read_only(statement):
        return
    if statement.startswith(("alter session", "create", "alter", "drop", "truncate")):
        # Schema changes are operator maintenance, never normal request writes.
        conn._archive_guarded = False
        return
    if getattr(conn, "_archive_guarded", False) and conn.transaction_in_progress:
        return
    conn._archive_checking = True
    try:
        await store.enter(conn, conn._archive_epoch)
        conn._archive_guarded = True
    finally:
        conn._archive_checking = False


@asynccontextmanager
async def statement(conn: Any, sql: str):
    text = re.sub(r"/\*.*?\*/|--[^\n]*", "", sql, flags=re.S).strip().lower()
    ddl = text.startswith(("create ", "alter ", "drop ", "truncate ", "comment ", "rename "))
    if (
        ddl
        and not text.startswith("alter session")
        and getattr(conn, "_archive_bound", False)
        and not getattr(conn, "_archive_maintenance", False)
    ):
        # DDL implicitly commits its own session. A second short-lived session keeps
        # the shared fence lock until DDL finishes, including on cancellation.
        async with conn._archive_barrier() as barrier:
            barrier._archive_checking = True
            try:
                await store.enter(barrier, conn._archive_epoch)
                yield
            finally:
                barrier._archive_checking = False
    else:
        await before(conn, sql)
        yield


def _final_migration(mark: dict[str, Any]) -> bool:
    # A final migration that was abandoned, or that failed (glm.archive.restore.clear_restore_mark):
    # the archive is loaded and verified either way, and only the forward migration remains.
    return mark["state"] == "migrating" or (
        mark["state"] == "failed" and mark.get("phase") == "migrating"
    )


@asynccontextmanager
async def migration(conn: Any):
    """Check the same admission on whichever session needs the fence lock."""
    from glm.archive.errors import MigrationRunning, NotPrepared, RestoreRunning
    from glm.archive.settings import ArchiveSettings
    from glm.store.archive import restore_mark

    if getattr(conn, "_archive_maintenance", False) or not getattr(conn, "_archive_bound", False):
        yield
        return
    if conn._archive_epoch is None:
        # Only explicit operator migration can initialize a schema with no fence yet.
        # A normal unobserved write is refused by enter(), never lazily admitted.
        if await store.generation(conn) is not None:
            raise RestoreRunning("Refresh notebook readiness before migrating this database")
        conn._archive_maintenance = True
        try:
            yield
        finally:
            conn._archive_maintenance = False
            if conn.is_healthy() and not getattr(conn, "tainted", False):
                current = await store.generation(conn)
                conn._archive_observe(current)
                conn._archive_epoch = current
                epochs()[(conn.dsn, conn.username)] = current
        return
    mark = await restore_mark(conn)
    if not mark or not _final_migration(mark):

        async def enter(barrier: Any) -> None:
            await store.enter(barrier, conn._archive_epoch)

        yield enter
        return

    # Only recovery of a failed/abandoned final migration may use the closed fence.
    # Recheck the same restore's ownership every time the exclusive lock is taken.
    async def recover(barrier: Any) -> None:
        try:
            await store.exclusive(barrier, nowait=True)
        except NotPrepared as exc:
            from glm.db.migrations import MIGRATION_RUNNING

            raise MigrationRunning(MIGRATION_RUNNING) from exc
        current = await restore_mark(barrier)
        if (
            not current
            or current["restore_id"] != mark["restore_id"]
            or not _final_migration(current)
            or (
                current["state"] == "migrating"
                and current["age_seconds"] < ArchiveSettings().running_seconds
            )
        ):
            raise RestoreRunning(
                "The restore is still running; wait before recovering its migration"
            )

    yield recover
