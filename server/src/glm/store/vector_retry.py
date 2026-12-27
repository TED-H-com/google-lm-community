"""Retry a vector-table read once when a rebuild removed its captured set."""

import re
from collections.abc import Awaitable, Callable

import oracledb

from glm.db.registry import DatabaseRegistry
from glm.db.sql import error_code, one
from glm.dto import EmbeddingSet
from glm.store import vectors


async def on_active_set[T](
    registry: DatabaseRegistry,
    slug: str,
    item: EmbeddingSet,
    operation: Callable[[EmbeddingSet], Awaitable[T]],
) -> tuple[EmbeddingSet, T]:
    try:
        return item, await operation(item)
    except oracledb.Error as exc:
        if error_code(exc) != 942:
            raise
        named = re.search(
            r'table or view (?:"[^"]+"\.)?"([^"]+)" does not exist', str(exc), re.IGNORECASE
        )
        if named and named.group(1).upper() != item.table_name.upper():
            raise
        async with registry.connection(slug) as conn:
            current = await vectors.active(conn)
            table = await one(
                conn,
                "select table_name from user_tables where table_name=:name",
                {"name": item.table_name.upper()},
            )
        if current.id == item.id or table is not None:
            raise
        return current, await operation(current)
