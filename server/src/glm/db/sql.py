"""Thin-mode SQL helpers. Repositories never commit: their caller owns the transaction."""

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

import oracledb

from glm.db import events

Connection = oracledb.AsyncConnection
oracledb.defaults.fetch_lobs = False

DATABASE_UNAVAILABLE_MESSAGE = "The notebook database is unavailable; try again later"
SESSION_LIMIT_MESSAGE = (
    "Database session limit reached; try again later / 資料庫連線已達上限，請稍後再試"
)
_SESSION_LIMIT_CODES = {18, 20, 2391, 12516, 12519, 12520}


def identifier(name: str) -> str:
    """Validate generated/configured SQL identifiers before interpolation (never user SQL)."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", name):
        raise ValueError(f"Invalid Oracle identifier: {name!r}")
    return name.upper()


def error_code(exc: Exception) -> int:
    return getattr(exc.args[0], "code", 0) if exc.args else 0


def _causes(error: BaseException) -> Iterator[BaseException]:
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__context__ is not None:
            pending.append(current.__context__)
        if current.__cause__ is not None:
            pending.append(current.__cause__)


def public_database_error(exc: BaseException, *, refused: bool = False) -> str:
    """Stable client text: description, class, and ORA number. Never the driver message."""
    description = (
        "The notebook database refused the change" if refused else DATABASE_UNAVAILABLE_MESSAGE
    )
    code = 0
    for current in _causes(exc):
        candidate = error_code(current) if isinstance(current, Exception) else 0
        if not candidate and isinstance(current, oracledb.Error):
            match = re.search(r"\bORA-(\d{5})\b", str(current))
            candidate = int(match.group(1)) if match else 0
        if isinstance(candidate, int) and candidate > 0:
            if not code or candidate in _SESSION_LIMIT_CODES:
                code = candidate
            if candidate in _SESSION_LIMIT_CODES:
                break
    kind = type(exc).__name__
    if isinstance(code, int) and code > 0:
        return f"{description} ({kind}, ORA-{code:05d})"
    return f"{description} ({kind})"


def session_limit(error: BaseException | str | None) -> bool:
    """Recognize Oracle session and listener capacity refusals, including wrapped errors."""
    pattern = r"\bORA-(?:00018|00020|02391|12516|12519|12520)\b"
    if isinstance(error, BaseException):
        for current in _causes(error):
            if getattr(current, "session_limit", False) is True:
                return True
            if isinstance(current, oracledb.Error) and (
                error_code(current) in _SESSION_LIMIT_CODES or re.search(pattern, str(current))
            ):
                return True
    return isinstance(error, str) and bool(re.search(pattern, error))


async def execute(conn: Connection, sql: str, binds: dict[str, Any] | None = None) -> int:
    with conn.cursor() as cursor:
        values = binds or {}
        types = {}
        for key, value in values.items():
            if isinstance(value, (dict, list)):
                types[key] = oracledb.DB_TYPE_JSON
            elif isinstance(value, datetime):
                types[key] = oracledb.DB_TYPE_TIMESTAMP_TZ
            elif isinstance(value, str) and len(value.encode()) > 4000:
                types[key] = oracledb.DB_TYPE_CLOB
        if types:
            cursor.setinputsizes(**types)
        await cursor.execute(sql, values)
        return cursor.rowcount


async def executemany(
    conn: Connection,
    sql: str,
    values: list[dict[str, Any]],
    types: dict[str, Any] | None = None,
) -> int:
    """One array-DML operation; errors propagate for the caller's savepoint/transaction rollback.

    Explicit types are useful for nullable JSON and vectors. Strings are sized across
    the array by the driver; avoid per-row temporary CLOB locators for normal passages.
    """
    if not values:
        return 0
    with conn.cursor() as cursor:
        if types:
            cursor.setinputsizes(**types)
        await cursor.executemany(sql, values)
        return cursor.rowcount


def json_numbers(value: Any) -> Any:
    """Oracle JSON NUMBER is Decimal; preserve JSON numbers instead of Pydantic strings."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_numbers(item) for item in value]
    return value


def _record(names: list[str], row: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip(names, map(json_numbers, row), strict=True))


async def rows(
    conn: Connection, sql: str, binds: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    with conn.cursor() as cursor:
        await cursor.execute(sql, binds or {})
        names = [col.name.lower() for col in cursor.description or []]
        return [_record(names, row) for row in await cursor.fetchall()]


async def one(
    conn: Connection, sql: str, binds: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Read only the first row, including for queries that return multiple matches."""
    with conn.cursor() as cursor:
        cursor.arraysize = cursor.prefetchrows = 1
        await cursor.execute(sql, binds or {})
        row = await cursor.fetchone()
        if row is None:
            return None
        return _record([col.name.lower() for col in cursor.description or []], row)


@asynccontextmanager
async def transaction(conn: Connection) -> AsyncIterator[Connection]:
    """Commit on success, rollback on any exception (including cancellation). No nesting."""
    try:
        yield conn
        if conn.transaction_in_progress:
            await conn.commit()
        events.released(conn)
    except BaseException:
        if (
            conn.is_healthy()
            and not getattr(conn, "tainted", False)
            and conn.transaction_in_progress
        ):
            await conn.rollback()
        events.released(conn)
        raise


def pagination(limit: int, cursor: str | None) -> dict[str, Any]:
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if cursor is not None and not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", cursor):
        raise ValueError("cursor must be a ULID returned as next_cursor")
    return {"page_limit": limit + 1, "page_cursor": cursor}
