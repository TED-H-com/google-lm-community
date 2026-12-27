"""Operation-specific deadlines for bulk Oracle work, restored before returning a session."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress

import oracledb

from glm.db.sql import Connection


@contextmanager
def call_limit(conn: Connection, seconds: float) -> Iterator[None]:
    previous = conn.call_timeout
    conn.call_timeout = int(seconds * 1000)
    try:
        yield
    finally:
        # Cancellation can already have discarded this session through SafeConnection.
        with suppress(oracledb.Error):
            conn.call_timeout = previous
