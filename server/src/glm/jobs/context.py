"""Handler context: acquire short-lived connections, report progress, observe cancellation."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, transaction
from glm.dto import Job, JsonObject, now
from glm.store import jobs


class JobContext:
    def __init__(self, registry: DatabaseRegistry, slug: str, job: Job) -> None:
        self.registry, self.slug, self.job = registry, slug, job

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Connection]:
        """Acquire a connection; writes need an explicit commit or transaction() block."""
        async with self.registry.connection(self.slug) as conn:
            yield conn

    async def progress(self, progress: JsonObject) -> None:
        async with self.connection() as conn, transaction(conn):
            await jobs.heartbeat(conn, self.job, self.registry.settings.lease_seconds, progress)

    async def cancelled(self, conn: Connection | None = None) -> bool:
        if conn is None:
            async with self.connection() as connection:
                return await self.cancelled(connection)
        current = await jobs.get(conn, self.job.id)
        return (
            current is None
            or current.state != "running"
            or (
                current.locked_by != self.job.locked_by
                or current.attempts != self.job.attempts
                or current.lease_until is None
                or current.lease_until <= now()
            )
        )
