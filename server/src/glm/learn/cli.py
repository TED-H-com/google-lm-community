"""Shared wrappers for the independently discovered CLI groups."""

from typing import Any

from glm.cli.common import run
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.learn.settings import RunInput
from glm.store import learn


def listing(slug: str, kind: str, state: str | None = None) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            return await learn.listing(conn, kind, state)

    run(operation)


def enqueue(slug: str, options: RunInput) -> None:
    async def operation(reg: DatabaseRegistry) -> Any:
        async with reg.connection(slug) as conn, transaction(conn):
            return await learn.request_run(conn, options, "user:cli")

    run(operation)
