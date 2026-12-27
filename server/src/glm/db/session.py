"""Keep cancellation away from python-oracledb's in-flight protocol futures.

A driver-supported connection subclass retains the normal Connection/Cursor/LOB
interfaces. Public async calls run in a shielded owned task. Cancellation sends a
driver break, joins the round trip and discards the session. The protocol Future
stays intact while packets arrive (python-oracledb 3.4.2).

A session is closed only when no call is in flight on it. The call is ended first
(`SafeConnection._quiet`): by its own caller when that caller is cancelled, and by the
pool before it closes a session it has lent out (`SafeConnection.interrupt`). A caller
whose call the pool ended is told so with an error; only a caller that was cancelled
itself sees a cancellation. The close is the driver's close of a standalone connection
(`SafeConnection.hang_up`), which takes the same lock as a call. See `glm.db.pool` for
why the sessions are not the driver's pooled ones.
"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from contextvars import ContextVar
from functools import wraps
from typing import Any, cast

import oracledb

from glm.asyncio_tools import protected

logger = logging.getLogger(__name__)
_inside: ContextVar[object | None] = ContextVar("glm_driver_call", default=None)
INTERRUPTED = "This database session was interrupted; it is not reused"


class SafeConnection(oracledb.AsyncConnection):
    _archive_barrier: Callable[[], Any]
    _archive_observe: Callable[[str | None], None]
    _open_migration_lock: Callable[[], AbstractAsyncContextManager["SafeConnection"]] | None = None
    tainted = False
    disposed = False
    abort: Callable[[], Awaitable[None]] | None = None
    budget_release: Callable[[], None] | None = None
    budget_identify: Callable[[str], None] | None = None
    budget_ready: Callable[[], None] | None = None
    _call: asyncio.Task[Any] | None = None  # the driver call in flight, if there is one
    _logoff_task: asyncio.Task[None] | None = None

    def cursor(self, scrollable: bool = False) -> "SafeCursor":
        if self.tainted:
            # It may be closed already, and a cursor cannot even be made on a closed session.
            raise oracledb.InterfaceError(INTERRUPTED)
        return SafeCursor(
            cast(Any, self), scrollable
        )  # Driver constructor annotation is sync-only.

    async def _io(self, call: Callable[[], Awaitable[Any]]) -> Any:
        if self.tainted:
            raise oracledb.InterfaceError(INTERRUPTED)
        if _inside.get() is self:
            return await call()

        async def run() -> Any:
            token = _inside.set(self)
            try:
                return self._adopt(await call())
            finally:
                _inside.reset(token)

        task = asyncio.create_task(run(), name="glm-oracle-call")
        self._call = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self.tainted = True
            caller = asyncio.current_task()
            if task.cancelled() and not (caller and caller.cancelling()):
                # Ended by the owner of the pool (interrupt). Nobody cancelled this caller,
                # and a cancellation it did not ask for would pass for one that it did.
                raise oracledb.InterfaceError(
                    "This database session was closed while a call was in flight"
                ) from None
            await protected(self._abort_call(task))
            raise
        finally:
            if self._call is task:
                self._call = None

    async def interrupt(self) -> bool:
        """End the call in flight and refuse new ones; whether the session is now quiet.

        For the pool, before it closes a session that somebody may still be using.
        """
        self.tainted = True
        task = self._call
        return task is None or await self._quiet(task)

    @property
    def in_call(self) -> bool:
        """Whether a call is in flight on this session."""
        return self._call is not None and not self._call.done()

    async def hang_up(self) -> bool:
        """Close the session, within a bound; whether it is closed now.

        This is the driver's own close of a standalone connection: it rolls back, logs off
        and disconnects under the lock that every call takes, so it waits behind a call in
        flight and never runs under one. Give rollback and logoff the normal 15-second
        call budget: a quarter-second timeout can leave a healthy session connected
        after the pool has finished closing. Bound the whole attempt as well.
        """
        self.tainted = True
        previous = self._logoff_task
        if previous is not None:
            if not previous.done():
                return False
            self._logoff_task = None
            if not previous.cancelled():
                error = previous.exception()
                if (
                    error is None
                    or getattr(error.args[0] if error.args else None, "full_code", "") == "DPY-1001"
                ):
                    return True

        async def logoff() -> None:
            # python-oracledb 3.4.2 suppresses DatabaseError from its close. If
            # close's implicit rollback receives the interrupted call's ORA-01013,
            # it skips logoff/disconnect but clears the public connection handle.
            # Drain cancellation replies with an explicit rollback while the
            # handle still exists. Both a break and forced cancellation can have
            # replies pending. The enclosing close deadline bounds this loop.
            while self.is_healthy() and self.transaction_in_progress:
                try:
                    await oracledb.AsyncConnection.rollback(self)
                except oracledb.DatabaseError as exc:
                    if getattr(exc.args[0], "code", None) != 1013:
                        raise
                else:
                    break
            await oracledb.AsyncConnection.close(self)

        for _attempt in range(2):
            with suppress(oracledb.Error):
                self.call_timeout = 15000
            # Not self.close(): that one is guarded and refuses an interrupted session.
            closing = asyncio.create_task(logoff(), name="glm-oracle-logoff")
            self._logoff_task = closing

            def observed(task: asyncio.Task[None]) -> None:
                if not task.cancelled():
                    task.exception()

            closing.add_done_callback(observed)
            done, _ = await asyncio.wait([closing], timeout=35)
            timed_out = not done
            if timed_out:
                closing.cancel()
                done, _ = await asyncio.wait([closing], timeout=1)
                if not done:
                    # Never start a second close underneath a protocol call still running.
                    return False
            self._logoff_task = None
            if timed_out:
                continue
            if closing.cancelled():
                continue
            error = closing.exception()
            if error is None:
                return True
            if getattr(error.args[0] if error.args else None, "full_code", "") == "DPY-1001":
                return True  # It was not connected any more.
        return not self.is_healthy()

    async def _quiet(self, task: asyncio.Task[Any]) -> bool:
        """Bring a call to an end, and say whether it ended.

        A break ends a running statement at once (measured: a query across a large join ends
        with ORA-01013 in milliseconds). A call the server does not interrupt, a sleep or a
        wait behind a dead link, is then cancelled. The driver answers a cancellation by
        sending a break of its own and waiting for the server to acknowledge it, so the first
        cancellation can wait as long as the call would have; the next one ends that wait.
        """
        # Let an already-buffered fetch finish before sending a break: a break sent to a
        # session with no call in flight is answered during whatever the session does next.
        done, _ = await asyncio.wait([task], timeout=0)
        if not done:
            with suppress(oracledb.Error):
                self.cancel()  # A driver break, not cancellation of its protocol Future.
            done, _ = await asyncio.wait([task], timeout=1)
        for _attempt in range(3):
            if done:
                break
            task.cancel()
            done, _ = await asyncio.wait([task], timeout=0.5)
        return bool(done)

    async def _abort_call(self, task: asyncio.Task[Any]) -> None:
        if not await self._quiet(task):
            # A close would wait behind this call for as long as the call lasts. The session
            # stays lent out, so it keeps its place in the pool's count; the pool tries once
            # more when it is closed itself.
            self.disposed = True
            logger.error("A database call could not be ended; its session is abandoned")
            return
        if self.abort:
            # The session's last statement was interrupted, so it is closed, not lent again.
            await self.abort()
            self.disposed = True
        with suppress(BaseException):
            await task

    def _adopt(self, value: Any) -> Any:
        if isinstance(value, oracledb.AsyncLOB) and not getattr(value, "_glm_guarded", False):
            # Keep the genuine bindable LOB object and its ownership/finalizer; guard its
            # instance methods, including LOBs returned by output handlers or SQL rows.
            for name, method in inspect.getmembers(value, inspect.iscoroutinefunction):
                if not name.startswith("_"):
                    setattr(value, name, _lob_call(self, method))
            cast(Any, value)._glm_guarded = True
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._adopt(item)
        elif isinstance(value, dict):
            for item in value.values():
                self._adopt(item)
        return value


class SafeCursor(oracledb.AsyncCursor):
    def __exit__(self, *exc: Any) -> None:
        try:
            super().__exit__(*exc)
        except oracledb.InterfaceError:
            # The cancellation path already dropped this session. Cursor.__exit__'s
            # connected check must not replace the original cancellation with DPY-1001.
            if not getattr(self.connection, "disposed", False):
                raise

    async def __aexit__(self, *exc: Any) -> None:
        self.__exit__(*exc)


def _lob_call(conn: SafeConnection, method: Callable) -> Callable:
    @wraps(method)
    async def guarded(*args: Any, **kwargs: Any) -> Any:
        return await conn._io(lambda: method(*args, **kwargs))

    return guarded


def _guard(base: type, name: str, cursor: bool) -> Callable:
    @wraps(getattr(base, name))
    async def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        conn = self.connection if cursor else self
        if cursor and name in {"execute", "executemany", "callproc", "callfunc"}:
            from glm.archive.fence import statement

            sql = args[0] if args else kwargs.get("statement")
            sql = sql or self.statement
            if name in {"callproc", "callfunc"}:
                sql = "begin"  # Stored procedures may write.
            if sql is not None:
                async with statement(conn, sql):
                    return await conn._io(lambda: getattr(base, name)(self, *args, **kwargs))
        elif not cursor and name in {"commit", "rollback"}:
            conn._archive_guarded = False
        # Resolve the driver's method at call time: code that instruments the driver
        # class itself (statement counters in tests, tracing) must keep seeing calls.
        return await conn._io(lambda: getattr(base, name)(self, *args, **kwargs))

    return guarded


# Preserve the driver's public signatures (including future public coroutine methods)
# and its synchronous attributes/var/bind API. Private connect/close internals are
# intentionally left to the pool owner. Async iteration needs the same protection.
for _target, _base, _cursor in (
    (SafeConnection, oracledb.AsyncConnection, False),
    (SafeCursor, oracledb.AsyncCursor, True),
):
    for _name, _ in inspect.getmembers(_base, inspect.iscoroutinefunction):
        if not _name.startswith("_") or _name == "__anext__":
            setattr(_target, _name, _guard(_base, _name, _cursor))
