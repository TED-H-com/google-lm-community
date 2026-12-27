"""Lease-fenced short transactions and durable, conservatively charged operations."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from glm.db.sql import Connection, transaction
from glm.jobs.context import JobContext
from glm.learn.settings import Policy
from glm.store import learn


class Runtime:
    def __init__(self, ctx: JobContext, policy: Policy, owner: str | None = None) -> None:
        self.ctx, self.policy = ctx, policy
        self.owner = owner or ctx.job.id

    @asynccontextmanager
    async def write(self) -> AsyncIterator[Connection]:
        async with self.ctx.connection() as conn, transaction(conn):
            await learn.lock(conn, self.ctx.job)
            yield conn

    async def checkpoint(self, key: str) -> dict[str, Any] | None:
        async with self.ctx.connection() as conn:
            return await learn.checkpoint(conn, self.owner, key)

    async def save(self, key: str, result: dict[str, Any]) -> None:
        async with self.write() as conn:
            await learn.save_checkpoint(conn, self.owner, key, result)

    async def model_failure(self, key: str, input_hash: str) -> dict[str, Any] | None:
        async with self.ctx.connection() as conn:
            return await learn.model_failure(conn, key, input_hash)

    async def save_model_failure(
        self,
        key: str,
        input_hash: str,
        error: str,
        *,
        verification: bool = False,
    ) -> None:
        entry = {
            "failed": True,
            "error": error[:500],
            "input_hash": input_hash,
            "verification": verification,
        }
        async with self.write() as conn:
            await learn.save_model_failure(conn, key, entry)
            await learn.save_checkpoint(conn, self.owner, "model:" + key, entry)

    async def reserve(self, **amounts: int) -> str:
        async with self.write() as conn:
            return await learn.reserve(conn, self.policy, amounts)
