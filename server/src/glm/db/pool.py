"""A small pool of sessions for one database, kept here instead of in the driver.

python-oracledb's asyncio pool (3.4.2) has three properties this application cannot
live with, and none of them can be repaired from outside the pool:

- It closes a session without taking the lock that the session's calls take. Closing a
  pool, or dropping a session, while a statement is running on it ends the process with a
  segmentation fault.
- It logs a dropped session off while holding the pool's own lock, so one session whose
  server has stopped answering stalls every acquire and release for two call timeouts.
- A session that finishes connecting after its pool was closed, for a caller that has
  stopped waiting, stays connected and is referenced by nothing that will ever close it.
  A database that allows thirty sessions does not get them back.

So the sessions here are standalone connections. Each is closed through the driver's own
close, which waits its turn behind a call in flight, and each is at every moment in
exactly one place: at rest, lent out, being opened by a task of this pool, or being
closed by one. A caller that stops waiting loses nothing and leaves nothing behind, and a
session is only being opened while somebody is waiting for one.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from weakref import WeakSet

import oracledb

from glm.db.session import SafeConnection

logger = logging.getLogger(__name__)

Connect = Callable[[], Awaitable[SafeConnection]]
Prepare = Callable[[SafeConnection], Awaitable[None]]
Offer = tuple[SafeConnection, float]  # A session and when it came to rest.
MAX_OPENING = 4


class PoolRetired(oracledb.InterfaceError):
    """A registry can retry a caller against the pool that replaces this one."""


class SessionPool:
    """At most ``max`` sessions. Callers wait for one in the order they arrived."""

    rest_limit = 60.0  # A session at rest for longer is checked before it is lent again.
    check_timeout = 5.0

    def __init__(self, connect: Connect, prepare: Prepare | None = None, *, max: int) -> None:
        self.max = max
        self._connect = connect
        self._prepare = prepare
        self._idle: list[tuple[SafeConnection, float]] = []
        self._lent: set[SafeConnection] = set()
        self._forced: WeakSet[SafeConnection] = WeakSet()
        self._opening: set[asyncio.Task[None]] = set()
        self._stopped: set[asyncio.Task[None]] = set()  # Attempts told to end; not ended yet.
        self._leaving: dict[SafeConnection, asyncio.Task[None]] = {}
        self._waiters: deque[asyncio.Future[Offer]] = deque()
        self._suspect = 0.0  # Sessions that came to rest before this are checked too.
        self._has_opened = False
        self._open = True
        self._replacing = False
        self._changed = asyncio.Event()
        self.predecessors: tuple[asyncio.Task[None], ...] = ()
        self.on_idle: Callable[[], None] | None = None

    @property
    def busy(self) -> int:
        """Sessions lent out."""
        return len(self._lent)

    @property
    def opened(self) -> int:
        """Sessions that are connected and usable: lent out or at rest."""
        return len(self._lent) + len(self._idle)

    @property
    def has_opened(self) -> bool:
        """Whether a session has opened with this pool."""
        return self._has_opened

    @property
    def vacant(self) -> bool:
        """No session is here or on its way and nobody waits: closing this pool costs nothing."""
        return self.empty and not self._waiting()

    @property
    def empty(self) -> bool:
        """No session is open, opening, stopping or closing."""
        return not (self._lent or self._idle or self._opening or self._stopped or self._leaving)

    async def wait_empty(self) -> None:
        while not self.empty:
            self._changed.clear()
            if not self.empty:
                await self._changed.wait()

    def was_forced(self, conn: SafeConnection) -> bool:
        return conn in self._forced

    async def acquire(self) -> SafeConnection:
        """Wait for a session. Cancelling the wait is safe at any moment."""
        while True:
            conn, rested = await self._take()
            if time.monotonic() - rested < self.rest_limit and rested >= self._suspect:
                return conn
            # The driver only learns that a link died when it next uses it.
            try:
                conn.call_timeout = int(self.check_timeout * 1000)
                await conn.ping()
            except oracledb.Error:
                self._suspect = time.monotonic()
                self._discard(conn)
            except BaseException:
                self._discard(conn)
                raise
            else:
                return conn

    async def release(self, conn: SafeConnection) -> None:
        """Take a session back for the next caller. One that is not clean is closed."""
        if conn not in self._lent:
            return
        if not self._open or conn.tainted or conn.in_call or not conn.is_healthy():
            self._retire(conn)
            return
        try:
            if conn.transaction_in_progress:
                await conn.rollback()
        except oracledb.Error:
            self._retire(conn)
            return
        except BaseException:
            self._retire(conn)
            raise
        if conn not in self._lent:
            return  # The pool was closed during the rollback and has taken the session.
        self._lent.discard(conn)
        conn.abort = None
        self._idle.append((conn, time.monotonic()))
        self._serve()
        if self.on_idle:
            self.on_idle()

    async def drop(self, conn: SafeConnection) -> None:
        """Close a session that must not be used again. The close itself is not awaited."""
        if conn in self._lent:
            self._retire(conn)

    def retire(self, *, replacing: bool = False) -> None:
        """Stop lending immediately; returned sessions and idle sessions are closed."""
        if self._open:
            self._open = False
            self._replacing = replacing
            while self._waiters:
                waiter = self._waiters.popleft()
                if not waiter.done():
                    error = PoolRetired if replacing else oracledb.InterfaceError
                    waiter.set_exception(error("The session pool was closed"))
            for task in self._opening:
                self._stopped.add(task)
                task.cancel()
            self._opening.clear()
            for conn, _ in self._idle:
                self._discard(conn)
            self._idle.clear()
            self._changed.set()

    def close_idle(self) -> None:
        """Make room for another database whose identity is not yet known."""
        for conn, _ in self._idle:
            self._discard(conn)
        self._idle.clear()
        self._changed.set()

    async def close(self) -> None:
        """Refuse callers from now on, end every call in flight and close every session."""
        self.retire()
        for conn in list(self._lent):
            self._forced.add(conn)
            self._discard(conn)
        while pending := [
            task for task in (*self._stopped, *self._leaving.values()) if not task.done()
        ]:
            await asyncio.wait(pending)

    def _waiting(self) -> int:
        return sum(1 for waiter in self._waiters if not waiter.done())

    async def _take(self) -> Offer:
        if not self._open:
            error = PoolRetired if self._replacing else oracledb.InterfaceError
            raise error("The session pool is closed")
        waiter: asyncio.Future[Offer] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        self._serve()
        try:
            return await waiter
        except asyncio.CancelledError:
            if not waiter.done():
                waiter.cancel()
            if waiter.cancelled():
                with suppress(ValueError):
                    self._waiters.remove(waiter)
                self._serve()  # Stops opening the session this caller was waiting for.
            elif waiter.exception() is None:
                # A session was handed over in the same moment; nobody received it.
                conn, rested = waiter.result()
                if conn in self._lent:
                    self._lent.discard(conn)
                    self._idle.append((conn, rested))
                    self._serve()
            raise

    def _serve(self) -> None:
        """Lend the sessions at rest to the callers who waited longest; open what is missing."""
        if not self._open:
            return
        while self._waiters and self._waiters[0].done():
            self._waiters.popleft()
        while self._idle and self._waiters:
            conn, rested = self._idle.pop()  # The one used last: the warmest.
            if not conn.is_healthy():
                self._suspect = time.monotonic()
                self._discard(conn)
                continue
            self._lent.add(conn)
            self._waiters.popleft().set_result((conn, rested))
            while self._waiters and self._waiters[0].done():
                self._waiters.popleft()
        wanted = self._waiting()
        # Nobody waits for these any more: a connection attempt is not left running alone.
        for task in list(self._opening)[wanted:]:
            self._opening.discard(task)
            self._stopped.add(task)
            task.cancel()
        limit = (MAX_OPENING if self._has_opened else 1) - len(self._opening) - len(self._stopped)
        room = (
            self.max
            - len(self._lent)
            - len(self._idle)
            - len(self._opening)
            - len(self._stopped)
            - len(self._leaving)
        )
        for _ in range(min(wanted - len(self._opening), room, limit)):
            task = asyncio.create_task(self._open_one(), name="glm-session-open")
            self._opening.add(task)
            task.add_done_callback(self._attempt_ended)

    def _attempt_ended(self, task: asyncio.Task[None]) -> None:
        self._opening.discard(task)
        self._stopped.discard(task)
        self._changed.set()
        if not task.cancelled() and task.exception() is not None:
            logger.error("Opening a database session failed", exc_info=task.exception())
        self._serve()

    async def _open_one(self) -> None:
        conn: SafeConnection | None = None
        task = asyncio.current_task()
        try:
            conn = await self._connect()
            self._has_opened = True
            if self._prepare is not None:
                await self._prepare(conn)
        except asyncio.CancelledError:
            if conn is not None:
                self._discard(conn)
            raise
        except Exception as exc:
            if conn is not None:
                self._discard(conn)
            else:
                self._has_opened = False
            if task in self._stopped:
                return  # Nobody was waiting for this attempt any more.
            if task is not None:
                self._opening.discard(task)
            # The caller who waited longest learns why; the others have attempts of their own.
            while self._waiters and self._waiters[0].done():
                self._waiters.popleft()
            if self._waiters:
                self._waiters.popleft().set_exception(exc)
            self._serve()
            return
        if task is not None:
            self._opening.discard(task)
        if self._open:
            self._idle.append((conn, time.monotonic()))
            self._serve()
        else:
            self._discard(conn)

    def _retire(self, conn: SafeConnection) -> None:
        if not conn.is_healthy():
            self._suspect = time.monotonic()  # The others may have lost their links too.
        self._discard(conn)

    def _discard(self, conn: SafeConnection) -> None:
        """Start closing a session. It counts against the limit until it is gone."""
        if conn in self._leaving:
            return
        self._lent.discard(conn)
        self._leaving[conn] = asyncio.create_task(self._close_one(conn), name="glm-session-close")

    async def _close_one(self, conn: SafeConnection) -> None:
        gone = False
        try:
            # A call can still be in flight: the pool is being closed under its callers, or
            # a caller left a task running on the session it gave back.
            for _attempt in range(3):
                try:
                    gone = await conn.interrupt() and await conn.hang_up()
                except Exception:
                    logger.exception("Closing a database session failed")
                if gone:
                    break
            if not gone:
                logger.error("A database session could not be closed; it is abandoned")
        finally:
            # No task will revisit this session after the bounded attempts.
            self._leaving.pop(conn, None)
            if conn.budget_release:
                conn.budget_release()
                conn.budget_release = None
            self._changed.set()
            self._serve()
