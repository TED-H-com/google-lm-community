"""The session pool against a real database: nothing is lost and nothing stays connected."""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import cast

import oracledb
import pytest
from conftest import Sandbox, admin_args

from glm.db import lifecycle
from glm.db.lifecycle import initialize
from glm.db.pool import SessionPool
from glm.db.registry import DatabaseRegistry, MissingNotebookConfiguration
from glm.db.session import SafeConnection
from glm.db.sql import execute, one

Count = Callable[..., Awaitable[int]]


@pytest.fixture
async def count(raw_db: Sandbox) -> AsyncIterator[Count]:
    """How many sessions the schema has on the server, beyond those it had at the start."""
    async with oracledb.connect_async(**admin_args()) as admin:

        async def now() -> int:
            row = await one(
                admin,
                "select count(*) n from v$session where username = :name",
                {"name": raw_db.config.user.upper()},
            )
            assert row is not None
            return row["n"]

        base = await now()

        async def extra(expected: int | None = None, seconds: float = 5) -> int:
            # The server forgets a session a moment after its socket has closed.
            deadline = time.monotonic() + seconds
            while True:
                found = await now() - base
                if expected is None or found == expected or time.monotonic() > deadline:
                    return found
                await asyncio.sleep(0.05)

        yield extra


async def pool_of(db: Sandbox, size: int) -> SessionPool:
    db.registry.settings.pool_max = size
    return await db.registry.pool(db.slug)


def identity(conn: SafeConnection) -> tuple[int, int]:
    return conn.session_id, conn.serial_num


def connector(db: Sandbox) -> Callable[[], Awaitable[SafeConnection]]:
    async def connect() -> SafeConnection:
        conn = await oracledb.connect_async(conn_class=SafeConnection, **db.config.connect_args())
        return cast(SafeConnection, conn)

    return connect


async def test_a_session_is_lent_again_and_rolled_back_first(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 2)
    first = await pool.acquire()
    assert (pool.busy, pool.opened) == (1, 1)
    await execute(first, "create table pool_probe (n number)")
    await execute(first, "insert into pool_probe values (1)")
    assert first.transaction_in_progress
    await pool.release(first)
    assert (pool.busy, pool.opened) == (0, 1)
    again = await pool.acquire()
    assert again is first and not again.transaction_in_progress
    assert await one(again, "select count(*) n from pool_probe") == {"n": 0}
    await pool.release(again)
    await pool.release(again)  # Giving back twice changes nothing.
    assert (pool.busy, pool.opened) == (0, 1)
    assert await count(1) == 1
    await pool.close()
    assert await count(0) == 0


async def test_callers_wait_in_order_within_the_limit(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 2)
    held = [await pool.acquire(), await pool.acquire()]
    waiting = [asyncio.create_task(pool.acquire()) for _ in range(3)]
    await asyncio.sleep(0.4)
    assert not any(task.done() for task in waiting)
    assert await count() == 2  # Nobody opened a third session for them.
    await pool.release(held[0])
    assert await asyncio.wait_for(waiting[0], 2) is held[0]
    waiting[1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting[1]
    await pool.release(held[1])
    assert await asyncio.wait_for(waiting[2], 2) is held[1]
    assert (pool.busy, pool.opened) == (2, 2)
    for conn in held:
        await pool.release(conn)
    assert await count() == 2
    await pool.close()
    assert await count(0) == 0


async def test_a_dropped_session_is_closed_and_refuses_calls(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 2)
    conn = await pool.acquire()
    was = identity(conn)
    await pool.drop(conn)
    assert pool.busy == 0
    assert await count(0) == 0
    with pytest.raises(oracledb.InterfaceError):
        await one(conn, "select 1 from dual")
    other = await pool.acquire()
    assert identity(other) != was
    assert await one(other, "select 1 n from dual") == {"n": 1}
    await pool.release(other)
    await pool.close()
    assert await count(0) == 0


async def test_callers_that_stop_waiting_leave_no_session(raw_db: Sandbox, count: Count) -> None:
    """Whatever moment a caller gives up at, the session it waited for is not left behind."""
    pool = await pool_of(raw_db, 3)
    received = 0
    for delay in (0, 0.001, 0.003, 0.01, 0.02, 0.03, 0.05, 0.08, 0.12, 0.2) * 2:
        callers = [asyncio.create_task(pool.acquire()) for _ in range(3)]
        await asyncio.sleep(delay)
        for caller in callers:
            caller.cancel()
        for outcome in await asyncio.gather(*callers, return_exceptions=True):
            if isinstance(outcome, SafeConnection):
                received += 1
                await pool.release(outcome)
            else:
                assert isinstance(outcome, asyncio.CancelledError), outcome
        assert pool.busy == 0
        assert pool.opened <= 3
    # Whatever did get opened is at rest in the pool, and the server agrees.
    assert await count(pool.opened) == pool.opened
    print("POOL_CANCELLED_WAITS received", received, "at rest", pool.opened, flush=True)
    await pool.close()
    assert await count(0) == 0


async def test_a_session_handed_to_a_caller_that_just_left_stays(raw_db: Sandbox) -> None:
    pool = await pool_of(raw_db, 1)
    held = await pool.acquire()
    waiting = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.05)
    await pool.release(held)  # Handed to the waiting caller, which has not run yet ...
    waiting.cancel()  # ... and now never receives it.
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert (pool.busy, pool.opened) == (0, 1)
    assert await asyncio.wait_for(pool.acquire(), 2) is held
    await pool.close()


async def test_an_attempt_nobody_waits_for_is_ended(raw_db: Sandbox, count: Count) -> None:
    """Also when the session exists already and is only being prepared."""
    preparing = asyncio.Event()

    async def prepare(conn: SafeConnection) -> None:
        preparing.set()
        await asyncio.sleep(30)

    pool = SessionPool(connector(raw_db), prepare, max=1)
    caller = asyncio.create_task(pool.acquire())
    await asyncio.wait_for(preparing.wait(), 5)
    assert await count(1) == 1
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert await count(0) == 0
    assert pool.vacant

    preparing.clear()
    caller = asyncio.create_task(pool.acquire())
    await asyncio.wait_for(preparing.wait(), 5)
    await pool.close()
    with pytest.raises(oracledb.InterfaceError):
        await caller
    assert await count(0) == 0


async def test_cancelled_checkouts_through_the_registry_leave_no_session(
    raw_db: Sandbox, count: Count
) -> None:
    async def use() -> None:
        async with raw_db.connection() as conn:
            await one(conn, "select 1 from dual")
            await asyncio.sleep(0.05)

    for delay in (0, 0.002, 0.01, 0.03, 0.06, 0.1) * 2:
        users = [asyncio.create_task(use()) for _ in range(6)]
        await asyncio.sleep(delay)
        for user in users:
            user.cancel()
        await asyncio.gather(*users, return_exceptions=True)
        assert (await raw_db.registry.pool(raw_db.slug)).busy == 0
    await raw_db.registry.close()
    assert await count(0) == 0


async def test_closing_refuses_waiters_and_ends_calls(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 1)
    entered = asyncio.Event()
    session: tuple[int, int] | None = None

    async def sleeper() -> str:
        nonlocal session
        conn = await pool.acquire()
        session = identity(conn)
        entered.set()
        try:
            await execute(conn, "begin dbms_session.sleep(30); end;")
        except oracledb.Error as exc:
            return type(exc).__name__
        return "finished"

    sleeping = asyncio.create_task(sleeper())
    await asyncio.wait_for(entered.wait(), 5)
    waiting = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.2)
    started = time.monotonic()
    await pool.close()
    assert session is not None
    async with oracledb.connect_async(**admin_args()) as admin:
        remaining = await one(
            admin,
            "select sid,serial#,process,program,module,action,client_identifier,event "
            "from v$session where sid=:sid and serial#=:serial",
            {"sid": session[0], "serial": session[1]},
        )
    with pytest.raises(oracledb.InterfaceError):
        await waiting
    assert await sleeping == "InterfaceError"
    assert remaining is None, remaining
    # Previously 5 s for close plus 5 s polling for the server session to disappear.
    # Keep that total budget, but require close itself to finish the server logoff.
    assert time.monotonic() - started < 10
    with pytest.raises(oracledb.InterfaceError):
        await pool.acquire()
    assert pool.busy == 0
    assert await count(0, seconds=0) == 0


async def kill(conn: SafeConnection) -> None:
    session = identity(conn)
    async with oracledb.connect_async(**admin_args()) as admin:
        await execute(admin, f"alter system kill session '{session[0]},{session[1]}' immediate")


async def test_sessions_that_died_at_rest_are_replaced(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 2)
    pair = [await pool.acquire(), await pool.acquire()]
    dead = {identity(conn) for conn in pair}
    for conn in pair:
        await pool.release(conn)
    for conn in pair:
        await kill(conn)
    # The first caller may be the one to find out; the pool then checks the others.
    conn = await pool.acquire()
    try:
        await one(conn, "select 1 from dual")
    except oracledb.Error:
        await pool.drop(conn)
    else:
        assert identity(conn) not in dead
        await pool.release(conn)
    for _ in range(3):
        conn = await pool.acquire()
        assert identity(conn) not in dead
        assert await one(conn, "select 1 n from dual") == {"n": 1}
        await pool.release(conn)
    assert pool.opened == 1
    assert await count(1) == 1
    await pool.close()
    assert await count(0) == 0


async def test_a_long_rest_is_followed_by_a_check(raw_db: Sandbox, count: Count) -> None:
    pool = await pool_of(raw_db, 2)
    conn = await pool.acquire()
    was = identity(conn)
    await pool.release(conn)
    await kill(conn)
    pool.rest_limit = 0  # Every session has rested too long.
    conn = await pool.acquire()
    assert identity(conn) != was
    assert await one(conn, "select 1 n from dual") == {"n": 1}
    await pool.release(conn)
    await pool.close()
    assert await count(0) == 0


async def test_a_session_given_back_under_a_call_is_closed(raw_db: Sandbox, count: Count) -> None:
    """A caller that leaves a task running on its session does not get that session reused."""
    pool = await pool_of(raw_db, 2)
    conn = await pool.acquire()
    running = asyncio.create_task(execute(conn, "begin dbms_session.sleep(30); end;"))
    await asyncio.sleep(0.3)
    await pool.release(conn)
    assert pool.busy == 0
    with pytest.raises(oracledb.Error):
        await asyncio.wait_for(running, 5)
    assert await count(0) == 0
    await pool.close()


async def test_a_failed_attempt_is_reported_to_the_caller(raw_db: Sandbox) -> None:
    async def refuse() -> SafeConnection:
        raise oracledb.OperationalError("no listener")

    pool = SessionPool(refuse, max=2)
    with pytest.raises(oracledb.OperationalError, match="no listener"):
        await pool.acquire()
    assert pool.vacant
    await pool.close()


async def test_quota_reload_keeps_the_pool_with_a_borrowed_session(
    raw_db: Sandbox, count: Count
) -> None:
    raw_db.registry.settings.pool_max = 1
    async with raw_db.connection():
        pool = await raw_db.registry.pool(raw_db.slug)
        raw_db.path.write_text(raw_db.path.read_text().replace("quota_gb = 20", "quota_gb = 10"))
        assert await raw_db.registry.pool(raw_db.slug) is pool
        assert await count() == 1


async def test_bootstrap_waits_for_a_borrowed_notebook_session(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = await pool_of(raw_db, 1)
    borrowed = await pool.acquire()
    started = asyncio.Event()
    original = lifecycle.one

    async def observe(conn, sql, binds=None):
        if "from all_users" in sql:
            started.set()
        return await original(conn, sql, binds)

    monkeypatch.setattr(lifecycle, "one", observe)
    admin = admin_args()
    task = asyncio.create_task(lifecycle.bootstrap(raw_db.config, admin["user"], admin["password"]))
    try:
        with suppress(TimeoutError):
            await asyncio.wait_for(started.wait(), 2)
        assert not started.is_set()
    finally:
        await pool.release(borrowed)
        await asyncio.wait_for(task, 10)
    assert started.is_set()


async def test_connection_change_waits_then_interrupts_a_stuck_borrower(
    raw_db: Sandbox, count: Count, tmp_path: Path
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 3, "pool_retire_grace_seconds": 0.5}
    )
    assert raw_db.config.password_env is not None
    password_file = tmp_path / "replacement-password"
    password_file.write_text(os.environ[raw_db.config.password_env])
    held = raw_db.connection()
    old = await held.__aenter__()
    raw_db.path.write_text(
        raw_db.path.read_text().replace(
            f'password_env = "{raw_db.config.password_env}"',
            f'password_file = "{password_file}"',
        )
    )
    acquired = asyncio.Event()

    async def use_new() -> None:
        async with raw_db.connection() as conn:
            assert await one(conn, "select 1 n from dual") == {"n": 1}
            acquired.set()

    task = asyncio.create_task(use_new())
    try:
        await asyncio.sleep(0.2)
        assert not acquired.is_set()
        assert await count() == 1
        await asyncio.wait_for(task, 5)
        with pytest.raises(oracledb.Error):
            await one(old, "select 1 from dual")
        assert await count() <= 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        with suppress(oracledb.InterfaceError):
            await held.__aexit__(None, None, None)


async def test_forced_retirement_fails_a_borrower_even_without_another_query(
    raw_db: Sandbox, tmp_path: Path
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "pool_retire_grace_seconds": 0.2}
    )
    assert raw_db.config.password_env is not None
    password_file = tmp_path / "replacement-password"
    password_file.write_text(os.environ[raw_db.config.password_env])
    with pytest.raises(oracledb.InterfaceError, match="temporarily unavailable"):
        async with raw_db.connection() as conn:
            raw_db.path.write_text(
                raw_db.path.read_text().replace(
                    f'password_env = "{raw_db.config.password_env}"',
                    f'password_file = "{password_file}"',
                )
            )
            await raw_db.registry.entries()
            await asyncio.sleep(0.5)
            assert cast(SafeConnection, conn).tainted


async def test_connection_change_waits_until_the_old_session_is_returned(
    raw_db: Sandbox, count: Count, tmp_path: Path
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 3, "pool_retire_grace_seconds": 5}
    )
    assert raw_db.config.password_env is not None
    password_file = tmp_path / "replacement-password"
    password_file.write_text(os.environ[raw_db.config.password_env])
    held = raw_db.connection()
    await held.__aenter__()
    raw_db.path.write_text(
        raw_db.path.read_text().replace(
            f'password_env = "{raw_db.config.password_env}"',
            f'password_file = "{password_file}"',
        )
    )
    acquired = asyncio.Event()

    async def use_new() -> None:
        async with raw_db.connection():
            acquired.set()

    task = asyncio.create_task(use_new())
    try:
        await asyncio.sleep(0.2)
        assert not acquired.is_set()
        assert await count() == 1
        await held.__aexit__(None, None, None)
        await asyncio.wait_for(task, 3)
        assert acquired.is_set()
        assert await count() <= 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await held.__aexit__(None, None, None)


async def test_a_draining_pool_timeout_reports_database_unavailable(
    raw_db: Sandbox, count: Count, tmp_path: Path
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 0.5, "pool_retire_grace_seconds": 5}
    )
    assert raw_db.config.password_env is not None
    password_file = tmp_path / "replacement-password"
    password_file.write_text(os.environ[raw_db.config.password_env])
    async with raw_db.connection():
        raw_db.path.write_text(
            raw_db.path.read_text().replace(
                f'password_env = "{raw_db.config.password_env}"',
                f'password_file = "{password_file}"',
            )
        )
        with pytest.raises(oracledb.InterfaceError, match="temporarily unavailable"):
            async with raw_db.connection():
                pass
        assert await count() == 1


async def test_repeated_connection_changes_cannot_bypass_a_draining_pool(
    raw_db: Sandbox, count: Count, tmp_path: Path
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 3, "pool_retire_grace_seconds": 5}
    )
    assert raw_db.config.password_env is not None
    first = tmp_path / "first-password"
    second = tmp_path / "second-password"
    first.write_text(os.environ[raw_db.config.password_env])
    second.write_text(os.environ[raw_db.config.password_env])
    held = raw_db.connection()
    await held.__aenter__()
    raw_db.path.write_text(
        raw_db.path.read_text().replace(
            f'password_env = "{raw_db.config.password_env}"', f'password_file = "{first}"'
        )
    )

    async def use() -> None:
        async with raw_db.connection():
            pass

    waiting = asyncio.create_task(use())
    newest: asyncio.Task[None] | None = None
    released = False
    try:
        await asyncio.sleep(0.2)
        raw_db.path.write_text(raw_db.path.read_text().replace(str(first), str(second)))
        newest = asyncio.create_task(use())
        await asyncio.sleep(0.2)
        assert not newest.done()
        assert await count() == 1
        await held.__aexit__(None, None, None)
        released = True
        await asyncio.wait_for(newest, 3)
        assert await count() <= 1
    finally:
        for task in (waiting, newest):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (waiting, newest) if task), return_exceptions=True)
        if not released:
            await held.__aexit__(None, None, None)


async def test_waiter_follows_a_second_connection_rotation(raw_db: Sandbox, tmp_path: Path) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 3, "pool_retire_grace_seconds": 5}
    )
    assert raw_db.config.password_env is not None
    first, second = tmp_path / "first", tmp_path / "second"
    first.write_text(os.environ[raw_db.config.password_env])
    second.write_text(os.environ[raw_db.config.password_env])
    held = raw_db.connection()
    await held.__aenter__()
    released = False
    waiter: asyncio.Task[None] | None = None
    try:
        raw_db.path.write_text(
            raw_db.path.read_text().replace(
                f'password_env = "{raw_db.config.password_env}"', f'password_file = "{first}"'
            )
        )
        intermediate = await raw_db.registry.pool(raw_db.slug)
        started = asyncio.Event()

        async def use() -> None:
            started.set()
            async with raw_db.connection() as conn:
                assert await one(conn, "select 1 n from dual") == {"n": 1}

        waiter = asyncio.create_task(use())
        await started.wait()
        await asyncio.sleep(0.1)
        assert not waiter.done()
        assert await raw_db.registry.pool(raw_db.slug) is intermediate
        raw_db.path.write_text(raw_db.path.read_text().replace(str(first), str(second)))
        await raw_db.registry.entries()
        await asyncio.sleep(0.1)
        assert not waiter.done()
        await held.__aexit__(None, None, None)
        released = True
        await waiter
    finally:
        if waiter and not waiter.done():
            waiter.cancel()
        if waiter:
            await asyncio.gather(waiter, return_exceptions=True)
        if not released:
            await held.__aexit__(None, None, None)


async def test_moving_to_existing_pool_waits_for_old_slug_pool(raw_db: Sandbox) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 2, "connect_timeout": 3, "pool_retire_grace_seconds": 5}
    )
    original = raw_db.path.read_text()
    dsn = raw_db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    other = original.replace("[databases.test]", "[databases.other]").replace(dsn, alternate)
    raw_db.path.write_text(original + other)
    async with raw_db.registry.connection("other"):
        pass
    held = raw_db.connection()
    await held.__aenter__()
    released = False
    acquired = asyncio.Event()

    async def use() -> None:
        async with raw_db.connection():
            acquired.set()

    task: asyncio.Task[None] | None = None
    try:
        raw_db.path.write_text(original.replace(dsn, alternate) + other)
        task = asyncio.create_task(use())
        await asyncio.sleep(0.2)
        assert not acquired.is_set()
        await held.__aexit__(None, None, None)
        released = True
        await asyncio.wait_for(task, 3)
        assert acquired.is_set()
    finally:
        if task and not task.done():
            task.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        if not released:
            await held.__aexit__(None, None, None)


async def test_pool_does_not_recreate_entry_removed_during_reload(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = raw_db.registry.entries
    snapshot_taken, resume = asyncio.Event(), asyncio.Event()
    pause = True

    async def paused_entries():
        nonlocal pause
        snapshot = await entries()
        if pause:
            pause = False
            snapshot_taken.set()
            await resume.wait()
        return snapshot

    monkeypatch.setattr(raw_db.registry, "entries", paused_entries)
    task = asyncio.create_task(raw_db.registry.pool(raw_db.slug))
    try:
        await asyncio.wait_for(snapshot_taken.wait(), 2)
        raw_db.path.write_text("")
        assert await entries() == {}
        resume.set()
        with pytest.raises(KeyError):
            await task
        assert raw_db.slug not in raw_db.registry._pools
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_cold_openings_do_not_preempt_each_other(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 2}
    )
    original = raw_db.path.read_text()
    dsn = raw_db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    raw_db.path.write_text(
        original + original.replace("[databases.test]", "[databases.other]").replace(dsn, alternate)
    )
    initialize_session = raw_db.registry._session_init

    async def slow_initialize(conn: SafeConnection) -> None:
        await asyncio.sleep(0.15)
        await initialize_session(conn)

    monkeypatch.setattr(raw_db.registry, "_session_init", slow_initialize)

    async def use(slug: str) -> None:
        async with raw_db.registry.connection(slug) as conn:
            assert await one(conn, "select 1 n from dual") == {"n": 1}

    await asyncio.gather(use("test"), use("other"))


async def test_cancelled_open_still_occupies_the_registry_pool(
    raw_db: Sandbox, count: Count, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_db.registry.settings.pool_max = 1
    raw_db.registry.settings.connect_timeout = 1
    preparing = asyncio.Event()
    stopping = asyncio.Event()
    finish = asyncio.Event()

    async def slow_prepare(conn: SafeConnection) -> None:
        preparing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopping.set()
            await finish.wait()

    monkeypatch.setattr(raw_db.registry, "_session_init", slow_prepare)
    pool = await raw_db.registry.pool(raw_db.slug)

    async def acquire() -> None:
        async with raw_db.connection():
            pass

    caller = asyncio.create_task(acquire())
    try:
        await asyncio.wait_for(preparing.wait(), 5)
        with pytest.raises(TimeoutError):
            await caller
        await asyncio.wait_for(stopping.wait(), 2)
        assert await count() == 1
        assert await raw_db.registry.pool(raw_db.slug) is pool
        with pytest.raises(TimeoutError):
            await acquire()
        assert await count() == 1
    finally:
        finish.set()
        await pool.close()


async def test_closing_session_still_occupies_the_registry_pool(
    raw_db: Sandbox, count: Count, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_db.registry.settings.pool_max = 1
    raw_db.registry.settings.connect_timeout = 0.5
    pool = await raw_db.registry.pool(raw_db.slug)
    conn = await pool.acquire()
    closing = asyncio.Event()
    finish = asyncio.Event()
    hang_up = conn.hang_up

    async def slow_close() -> bool:
        closing.set()
        await finish.wait()
        return await hang_up()

    monkeypatch.setattr(conn, "hang_up", slow_close)
    await pool.drop(conn)
    try:
        await asyncio.wait_for(closing.wait(), 2)
        with pytest.raises(TimeoutError):
            async with raw_db.connection():
                pass
        assert await raw_db.registry.pool(raw_db.slug) is pool
        assert await count() == 1
    finally:
        finish.set()
        await pool.close()


@pytest.mark.parametrize(
    "method,raises",
    [("interrupt", False), ("interrupt", True), ("hang_up", False), ("hang_up", True)],
)
async def test_failed_close_is_abandoned_and_replacement_connects(
    raw_db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
    raises: bool,
) -> None:
    raw_db.registry.settings = raw_db.registry.settings.model_copy(
        update={"pool_max": 1, "connect_timeout": 1.5, "pool_retire_grace_seconds": 0.1}
    )
    assert raw_db.config.password_env is not None
    password_file = tmp_path / "replacement-password"
    password_file.write_text(os.environ[raw_db.config.password_env])
    async with raw_db.connection() as borrowed:
        conn = cast(SafeConnection, borrowed)
    pool = await raw_db.registry.pool(raw_db.slug)
    interrupt, hang_up = conn.interrupt, conn.hang_up
    attempts = 0

    async def fail_close() -> bool:
        nonlocal attempts
        attempts += 1
        if raises:
            raise RuntimeError("injected close failure")
        return False

    monkeypatch.setattr(conn, method, fail_close)
    try:
        raw_db.path.write_text(
            raw_db.path.read_text().replace(
                f'password_env = "{raw_db.config.password_env}"',
                f'password_file = "{password_file}"',
            )
        )
        await raw_db.registry.entries()
        async with raw_db.connection() as replacement:
            assert await one(replacement, "select 1 n from dual") == {"n": 1}
        assert 2 <= attempts <= 3
        assert pool.empty
        assert conn.budget_release is None
        assert "abandon" in caplog.text.lower()
    finally:
        # The injected failure kept a real Oracle session open; close it even when the
        # old implementation left its completed task in the pool's accounting.
        monkeypatch.setattr(conn, "interrupt", interrupt)
        monkeypatch.setattr(conn, "hang_up", hang_up)
        await interrupt()
        await hang_up()
        pool._leaving.pop(conn, None)
        if conn.budget_release:
            conn.budget_release()
            conn.budget_release = None
        pool._changed.set()


async def test_timed_out_logoff_is_not_started_twice(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with raw_db.connection() as borrowed:
        conn = cast(SafeConnection, borrowed)
    original_close = oracledb.AsyncConnection.close
    release = asyncio.Event()
    closing_tasks: list[asyncio.Task[object]] = []

    async def delayed_close(current: oracledb.AsyncConnection) -> None:
        if current is conn:
            task = asyncio.current_task()
            assert task is not None
            closing_tasks.append(task)
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
        await original_close(current)

    monkeypatch.setattr(oracledb.AsyncConnection, "close", delayed_close)
    retry: asyncio.Task[bool] | None = None
    try:
        assert await asyncio.wait_for(conn.hang_up(), 45) is False
        assert len(closing_tasks) == 1
        retry = asyncio.create_task(conn.hang_up())
        await asyncio.wait([retry], timeout=0.1)
        assert len(closing_tasks) == 1
    finally:
        release.set()
        if retry:
            await asyncio.gather(retry, return_exceptions=True)
        await asyncio.gather(*closing_tasks, return_exceptions=True)


async def test_aliases_share_a_pool_and_its_session_limit(raw_db: Sandbox, count: Count) -> None:
    raw_db.registry.settings.pool_max = 1
    raw_db.path.write_text(
        raw_db.path.read_text()
        + raw_db.path.read_text().replace("[databases.test]", "[databases.alias]")
    )
    async with raw_db.connection():
        first = await raw_db.registry.pool(raw_db.slug)
        assert await raw_db.registry.pool("alias") is first
        assert await count() == 1


@pytest.mark.parametrize(
    "credential",
    [
        "password_file",
        "password_env",
        "password",
        "wallet_dir",
        "wallet_password_env",
        "wallet_password_file",
    ],
)
async def test_alias_with_other_credentials_cannot_use_shared_pool(
    raw_db: Sandbox,
    count: Count,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    credential: str,
) -> None:
    assert raw_db.config.password_env is not None
    secret_file = tmp_path / "other-password"
    secret_file.write_text("wrong-password")
    monkeypatch.setenv("GLM_ALIAS_PASSWORD", os.environ[raw_db.config.password_env])
    monkeypatch.setenv("GLM_ALIAS_WALLET_PASSWORD", "wallet-password")
    original = raw_db.path.read_text()
    alias = original.replace("[databases.test]", "[databases.copy]")
    if credential in {"password_file", "password_env", "password"}:
        value = {
            "password_file": str(secret_file),
            "password_env": "GLM_ALIAS_PASSWORD",
            "password": "wrong-password",
        }[credential]
        alias = alias.replace(
            f'password_env = "{raw_db.config.password_env}"', f'{credential} = "{value}"'
        )
    else:
        value = {
            "wallet_dir": str(tmp_path / "wallet"),
            "wallet_password_env": "GLM_ALIAS_WALLET_PASSWORD",
            "wallet_password_file": str(secret_file),
        }[credential]
        alias += f'{credential} = "{value}"\n'
    raw_db.path.write_text(original + alias)
    async with raw_db.connection():
        pool = await raw_db.registry.pool(raw_db.slug)
    with pytest.raises(MissingNotebookConfiguration):
        async with raw_db.registry.connection("copy"):
            pytest.fail("A differently configured alias used the existing connection")
    assert "test" in caplog.text and "copy" in caplog.text
    assert "copy" not in raw_db.registry._pools
    assert set(raw_db.registry._pools.values()) == {pool}
    assert await count() == 1


async def test_different_dsns_for_the_same_notebook_share_the_limit(
    raw_db: Sandbox, count: Count
) -> None:
    db = raw_db
    await initialize(db.registry, db.slug, "Notebook", "fake")
    await db.registry.close()
    db.registry.settings.pool_max = 1
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    db.path.write_text(
        db.path.read_text()
        + db.path.read_text()
        .replace("[databases.test]", "[databases.copy]")
        .replace(dsn, alternate)
    )
    entered = asyncio.Event()

    async def other() -> None:
        async with db.registry.connection("copy"):
            entered.set()
            await asyncio.Event().wait()

    task: asyncio.Task[None] | None = None
    try:
        async with db.connection():
            task = asyncio.create_task(other())
            await asyncio.sleep(0.5)
            assert await count() == 1
            assert not entered.is_set()
        await asyncio.wait_for(entered.wait(), 3)
        assert await count() <= 1
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_separate_registries_in_one_process_share_the_limit(
    raw_db: Sandbox, count: Count
) -> None:
    raw_db.registry.settings.pool_max = 1
    other_registry = DatabaseRegistry(raw_db.registry.settings)
    entered = asyncio.Event()

    async def other() -> None:
        async with other_registry.connection(raw_db.slug):
            entered.set()
            await asyncio.Event().wait()

    task: asyncio.Task[None] | None = None
    try:
        try:
            async with raw_db.connection():
                task = asyncio.create_task(other())
                await asyncio.sleep(0.5)
                assert await count() == 1
                assert not entered.is_set()
            await asyncio.wait_for(entered.wait(), 3)
            assert await count() <= 1
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await other_registry.close()


async def test_rotated_password_file_retires_its_pool(raw_db: Sandbox, tmp_path: Path) -> None:
    assert raw_db.config.password_env is not None
    secret = os.environ[raw_db.config.password_env]
    password_file = tmp_path / "password"
    password_file.write_text(secret)
    raw_db.path.write_text(
        raw_db.path.read_text().replace(
            f'password_env = "{raw_db.config.password_env}"',
            f'password_file = "{password_file}"',
        )
    )
    async with raw_db.connection():
        pass
    pool = await raw_db.registry.pool(raw_db.slug)
    password_file.write_text(secret + "x")
    assert await raw_db.registry.pool(raw_db.slug) is not pool
