"""Process-local hints only: schema cache invalidation and enqueue wakeups.

Oracle remains authoritative. Hints are best effort and carry no persisted state.
"""

from collections.abc import Callable
from typing import Literal
from weakref import WeakKeyDictionary, WeakMethod

import oracledb

DatabaseKey = tuple[str, str]
Event = Literal["schema", "jobs"]
Callback = Callable[[Event, DatabaseKey], None]
_listeners: list[WeakMethod] = []
_pending: WeakKeyDictionary[oracledb.AsyncConnection, DatabaseKey] = WeakKeyDictionary()


def key(conn: oracledb.AsyncConnection) -> DatabaseKey:
    return (conn.dsn or "", (conn.username or "").upper())


def subscribe(callback: Callback) -> None:
    """Subscribe a bound method without retaining its owner after shutdown."""
    _listeners.append(WeakMethod(callback))


def publish(event: Event, database: DatabaseKey) -> None:
    for reference in _listeners[:]:
        callback = reference()
        if callback is None:
            _listeners.remove(reference)
        else:
            callback(event, database)


def queued(conn: oracledb.AsyncConnection) -> None:
    _pending[conn] = key(conn)
    publish("jobs", key(conn))


def released(conn: oracledb.AsyncConnection) -> None:
    # Re-notify after a transaction/release, so an early pre-commit poll cannot miss it.
    database = _pending.pop(conn, None)
    if database is not None:
        publish("jobs", database)
