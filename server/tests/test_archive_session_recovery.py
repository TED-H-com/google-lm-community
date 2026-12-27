"""Five repetitions of each previously leaking restore path, with real session attribution."""
# ruff: noqa: F811

from pathlib import Path

import oracledb
import pytest
from archive_sessions import trace_sessions  # noqa: F401
from archive_support import target  # noqa: F401
from conftest import Sandbox, admin_args
from test_archive_phases import test_hard_kill_and_recover_each_phase as kill_phase
from test_archive_roundtrip import test_all_features_round_trip as http_roundtrip

from glm.db.registry import DatabaseRegistry
from glm.db.sql import rows


# Evidence for the session review, not a regression test: the kill-phase and HTTP restores it
# repeats already run once in the default suite, and ten repetitions take about a quarter hour.
@pytest.mark.measure
@pytest.mark.parametrize("repeat", range(5))
@pytest.mark.parametrize("kind", ["kill", "http"])
async def test_repeated_restore_sessions(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repeat: int,
    kind: str,
) -> None:
    if kind == "kill":
        await kill_phase(db, target, tmp_path, "finishing")
    else:
        await http_roundtrip(db, target, tmp_path, monkeypatch, "http", None)
    print("RECOVERY_REPEAT", kind, repeat, "passed", flush=True)


async def test_slow_logoff_does_not_abandon_parent_session(db: Sandbox, monkeypatch) -> None:
    """A real one-second server round trip during close exceeds the old 250 ms budget."""
    registry = DatabaseRegistry(db.registry.settings)
    async with registry.connection(db.slug) as conn:
        sid, serial = conn.session_id, conn.serial_num
    close = oracledb.AsyncConnection.close

    async def delayed(connection):
        if connection is conn:
            # Exercise the genuine protocol and call deadline, not a mocked DB response.
            with oracledb.AsyncConnection.cursor(connection) as cursor:
                await cursor.execute("begin dbms_session.sleep(1); end;")
        await close(connection)

    monkeypatch.setattr(oracledb.AsyncConnection, "close", delayed)
    try:
        await registry.close()
        async with oracledb.connect_async(**admin_args()) as admin:
            remaining = await rows(
                admin,
                "select sid,serial#,process,program,module,action,client_identifier,event "
                "from v$session where sid=:sid and serial#=:serial",
                {"sid": sid, "serial": serial},
            )
        print("SLOW_LOGOFF_REMAINING", remaining, flush=True)
        assert not remaining
    finally:
        # Even the red run must release its exact owned session; never kill one in Oracle.
        try:
            conn.call_timeout = 15000
            await close(conn)
        except oracledb.InterfaceError:
            pass  # Already closed by the tested path.
        await registry.close()
