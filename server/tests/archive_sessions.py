"""Identify every physical session, including importer children, without extra DB calls."""

import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import oracledb
import pytest

from glm.archive import fence
from glm.db.registry import DatabaseRegistry
from glm.db.session import SafeConnection
from glm.db.sql import error_code


def record(event: str, **values: Any) -> None:
    if path := os.getenv("GLM_ARCHIVE_TEST_SESSIONS"):
        line = json.dumps({"event": event, "pid": os.getpid(), "time": time.time(), **values})
        with Path(path).open("a") as file:
            file.write(line + "\n")


def install(patch=setattr) -> None:
    initialize = DatabaseRegistry._session_init
    hang_up = SafeConnection.hang_up
    pin = fence.pin
    execute = oracledb.AsyncCursor.execute
    driver_close = oracledb.AsyncConnection.close
    driver_rollback = oracledb.AsyncConnection.rollback

    async def traced_driver_rollback(conn, *args, **kwargs):
        try:
            return await driver_rollback(conn, *args, **kwargs)
        except BaseException as exc:
            record(
                "driver_rollback_error",
                **getattr(conn, "_archive_test_identity", {}),
                error=str(exc),
            )
            raise

    async def traced_driver_close(conn, *args, **kwargs):
        identity = getattr(conn, "_archive_test_identity", {})
        if identity:
            record("driver_close", **identity, healthy=conn.is_healthy())
        try:
            result = await driver_close(conn, *args, **kwargs)
            if identity:
                record("driver_closed", **identity)
            return result
        except BaseException as exc:
            if identity:
                record("driver_close_error", **identity, error=str(exc))
            raise

    async def traced_execute(cursor, statement, *args, **kwargs):
        try:
            return await execute(cursor, statement, *args, **kwargs)
        except oracledb.Error as exc:
            match = re.fullmatch(r"drop user (GLMT_[A-Z0-9]+) cascade", statement or "")
            if error_code(exc) == 1940 and match:
                # Also observe the shared source fixture: its retry must not conceal a
                # failed drop in these diagnostics. Query only the exact owned schema.
                with cursor.connection.cursor() as probe:
                    await execute(
                        probe,
                        "select sid,serial#,status,event,process,program,module,action,"
                        "client_identifier from v$session where username=:name",
                        {"name": match[1]},
                    )
                    record("drop_failed", username=match[1], sessions=await probe.fetchall())
            raise

    async def traced_init(self, conn):
        await initialize(self, conn)
        identity = {"username": conn.username, "sid": conn.session_id, "serial": conn.serial_num}
        conn._archive_test_identity = identity
        conn.module = "glm-archive-session-test"
        conn.client_identifier = f"archive:{os.getpid()}:{conn.session_id}:{conn.serial_num}"
        record("opened", **identity)

    async def traced_close(conn):
        identity = getattr(conn, "_archive_test_identity", {})
        record("closing", **identity, in_call=conn.in_call)
        try:
            result = await hang_up(conn)
            record("closed", **identity, acknowledged=result)
            return result
        except BaseException as exc:
            record("close_error", **identity, error=type(exc).__name__)
            raise

    def traced_pin(conn, slug, current):
        pin(conn, slug, current)
        conn.action = "notebook-operation"
        acquire = conn._archive_barrier

        @asynccontextmanager
        async def barrier():
            async with acquire() as session:
                session.action = "archive-fence-barrier"
                record("barrier", **getattr(session, "_archive_test_identity", {}))
                yield session

        conn._archive_barrier = barrier

    patch(DatabaseRegistry, "_session_init", traced_init)
    patch(SafeConnection, "hang_up", traced_close)
    patch(fence, "pin", traced_pin)
    patch(oracledb.AsyncCursor, "execute", traced_execute)
    patch(oracledb.AsyncConnection, "close", traced_driver_close)
    patch(oracledb.AsyncConnection, "rollback", traced_driver_rollback)


@pytest.fixture(autouse=True)
def trace_sessions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request):
    path = tmp_path / "session-identities.jsonl"
    monkeypatch.setenv("GLM_ARCHIVE_TEST_SESSIONS", str(path))
    tests = str(Path(__file__).parent)
    monkeypatch.setenv("PYTHONPATH", tests + os.pathsep + os.getenv("PYTHONPATH", ""))
    install(monkeypatch.setattr)
    record("case", name=request.node.nodeid)
    yield
    if path.exists():
        ledger = path.read_text()
        print("SESSION_LEDGER", ledger, flush=True)
        assert '"event": "drop_failed"' not in ledger, "A schema drop needed a retry; see ledger"
