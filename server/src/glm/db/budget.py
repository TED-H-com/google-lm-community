"""Process-wide admission for sessions whose notebook identity may not be known yet."""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from glm.db.pool import SessionPool


class Lease:
    def __init__(
        self, budget: SessionBudget, key: tuple[object, ...], limit: int, identity: str | None
    ) -> None:
        self.budget = budget
        self.key = key
        self.limit = limit
        self.identity = identity

    def identify(self, identity: str) -> None:
        self.budget.identify(self, identity)

    def release(self) -> None:
        self.budget.release(self)

    def ready(self) -> None:
        self.budget.ready(self)


class SessionBudget:
    """Reserve room before connecting, including sessions whose identity is still unknown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._migrations: set[tuple[str, str]] = set()
        self._leases: set[Lease] = set()
        self._pools: weakref.WeakKeyDictionary[SessionPool, asyncio.AbstractEventLoop] = (
            weakref.WeakKeyDictionary()
        )
        self._waiters: dict[asyncio.Future[None], None] = {}

    @contextmanager
    def migration_slot(self, key: tuple[str, str]) -> Iterator[None]:
        """One auxiliary lock session per DSN/user, outside the request pool.

        The migration already holds a request session. Waiting for a second slot
        here could deadlock an import or prevent another request seeing its fence.
        Oracle still arbitrates other processes and different DSNs.
        """
        from glm.archive.errors import MigrationRunning
        from glm.db.migrations import MIGRATION_RUNNING

        with self._lock:
            if key in self._migrations:
                raise MigrationRunning(MIGRATION_RUNNING)
            self._migrations.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._migrations.remove(key)

    def register(self, pool: SessionPool) -> None:
        with self._lock:
            self._pools[pool] = asyncio.get_running_loop()

    def _allowed(self, key: tuple[object, ...], limit: int) -> tuple[bool, str | None]:
        unknown = [lease for lease in self._leases if lease.identity is None]
        groups: dict[str, list[Lease]] = defaultdict(list)
        identity = None
        for lease in self._leases:
            if lease.identity is not None:
                groups[lease.identity].append(lease)
                if lease.key == key:
                    identity = lease.identity
        candidates = [groups[identity]] if identity is not None else [*groups.values(), []]
        for group in candidates:
            relevant = [*group, *unknown]
            if len(relevant) + 1 > min([limit, *(lease.limit for lease in relevant)]):
                return False, identity
        return True, identity

    async def acquire(self, key: tuple[object, ...], limit: int) -> Lease:
        while True:
            with self._lock:
                allowed, identity = self._allowed(key, limit)
                if allowed:
                    lease = Lease(self, key, limit, identity)
                    self._leases.add(lease)
                    return lease
                waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                self._waiters[waiter] = None
                pools = list(self._pools.items())
            for pool, loop in pools:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(pool.close_idle)
            try:
                await waiter
            finally:
                with self._lock:
                    self._waiters.pop(waiter, None)

    def identify(self, lease: Lease, identity: str) -> None:
        with self._lock:
            for current in self._leases:
                if current.key == lease.key:
                    current.identity = identity
        self.notify()

    def release(self, lease: Lease) -> None:
        with self._lock:
            self._leases.discard(lease)
        self.notify()

    def ready(self, lease: Lease) -> None:
        self.notify()

    def notify(self) -> None:
        with self._lock:
            waiters = list(self._waiters)
            self._waiters.clear()
        for waiter in waiters:
            loop = waiter.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._wake, waiter)

    @staticmethod
    def _wake(waiter: asyncio.Future[None]) -> None:
        if not waiter.done():
            waiter.set_result(None)


budget = SessionBudget()
