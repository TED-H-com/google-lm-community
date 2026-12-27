import asyncio
import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from glm.config import Settings
from glm.ops import supervisor
from glm.ops.settings import OpsSettings
from glm.ops.supervisor import supervise

CHILD_SCRIPT = """
import os, signal, subprocess, sys, time
from pathlib import Path

role = sys.argv[1]
pid_dir = Path(sys.argv[2])
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
(pid_dir / f"{role}.pid").write_text(f"{os.getpid()}\\n{grandchild.pid}\\n")

stopping = False
def _on_term(sig, frame):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, _on_term)
while not stopping:
    time.sleep(0.02)
# Simulate finishing in-flight work before exiting cleanly.
time.sleep(0.05)
(pid_dir / f"{role}.graceful").write_text("done")
sys.exit(0)
"""


def _read_pids(pid_file: Path) -> list[int]:
    if not pid_file.is_file():
        return []
    lines = pid_file.read_text().strip().splitlines()
    return [int(x) for x in lines if x.strip().isdigit()]


def _has_file(path: Path) -> bool:
    return path.is_file()


def _unlink(path: Path) -> None:
    path.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def _wait_for_pids(pid_file: Path, seconds: float = 5.0) -> list[int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pids = _read_pids(pid_file)
        if len(pids) == 2:
            return pids
        await asyncio.sleep(0.02)  # noqa: ASYNC110
    raise TimeoutError(f"Timed out waiting for {pid_file}")


async def test_supervise_starts_both_restarts_killed_and_cleans_process_groups(
    tmp_path: Path,
) -> None:
    stop = asyncio.Event()
    commands = {
        "api": [sys.executable, "-c", CHILD_SCRIPT, "api", str(tmp_path)],
        "worker": [sys.executable, "-c", CHILD_SCRIPT, "worker", str(tmp_path)],
    }
    options = OpsSettings(
        config_dir=tmp_path,
        supervisor_restarts=5,
        supervisor_backoff_seconds=0.05,
        supervisor_stable_seconds=60.0,
    )
    settings = Settings(shutdown_grace_seconds=2.0)
    task = asyncio.create_task(supervise(commands, stop=stop, settings=settings, options=options))

    api_pids = await _wait_for_pids(tmp_path / "api.pid")
    worker_pids = await _wait_for_pids(tmp_path / "worker.pid")
    assert all(_pid_alive(p) for p in api_pids + worker_pids)

    # Kill the worker leader abruptly; supervisor must kill its grandchild and restart worker.
    _unlink(tmp_path / "worker.pid")
    os.kill(worker_pids[0], signal.SIGKILL)
    new_worker_pids = await _wait_for_pids(tmp_path / "worker.pid")
    assert new_worker_pids[0] != worker_pids[0]
    assert not _pid_alive(worker_pids[1])
    assert _read_pids(tmp_path / "api.pid")[0] == api_pids[0]

    # Trigger graceful shutdown and verify in-flight work finishes and no process remains.
    t0 = time.monotonic()
    stop.set()
    rc = await asyncio.wait_for(task, timeout=5.0)
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < settings.shutdown_grace_seconds
    assert _has_file(tmp_path / "api.graceful")
    assert _has_file(tmp_path / "worker.graceful")
    for pid in api_pids + worker_pids + new_worker_pids:
        assert not _pid_alive(pid)


async def test_supervise_exits_nonzero_when_child_exhausts_restart_budget(
    tmp_path: Path,
) -> None:
    commands = {
        "api": [sys.executable, "-c", CHILD_SCRIPT, "api", str(tmp_path)],
        "worker": [str(tmp_path / "nonexistent-binary")],
    }
    options = OpsSettings(
        config_dir=tmp_path,
        supervisor_restarts=2,
        supervisor_backoff_seconds=0.02,
        supervisor_stable_seconds=60.0,
    )
    settings = Settings(shutdown_grace_seconds=1.0)
    rc = await asyncio.wait_for(
        supervise(commands, settings=settings, options=options),
        timeout=5.0,
    )
    assert rc == 1
    for pid in _read_pids(tmp_path / "api.pid"):
        assert not _pid_alive(pid)


async def test_supervise_resets_restart_counter_after_stable_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = """
import sys
from pathlib import Path
count_file = Path(sys.argv[1])
n = int(count_file.read_text()) if count_file.is_file() else 0
count_file.write_text(str(n + 1))
sys.exit(1)
"""
    # Real children still launch, exit and get reaped. Only the stability clock is
    # controlled: scheduler/startup/cleanup delay must not turn a short run into a
    # stable one at this deliberately tiny 100 ms threshold.
    clock = 0.0
    durations = iter((0.15, 0.15, 0.0))
    terminate = supervisor.terminate

    async def ended(process: asyncio.subprocess.Process, grace: float) -> None:
        nonlocal clock
        await terminate(process, grace)
        clock += next(durations, 0.0)

    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(supervisor, "terminate", ended)
    commands = {
        "flaky": [sys.executable, "-c", flaky, str(tmp_path / "runs.txt")],
    }
    options = OpsSettings(
        config_dir=tmp_path,
        supervisor_restarts=1,
        supervisor_backoff_seconds=0.02,
        supervisor_stable_seconds=0.1,
    )
    settings = Settings(shutdown_grace_seconds=1.0)
    rc = await asyncio.wait_for(
        supervise(commands, settings=settings, options=options),
        timeout=5.0,
    )
    assert rc == 1
    # Budget=1 allows 2 runs without reset; 2 stable runs (>0.1s) reset budget so 3 runs occur.
    assert int((tmp_path / "runs.txt").read_text()) == 3


@pytest.mark.parametrize(
    "sig",
    [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGKILL],
)
def test_supervisor_signals_and_sigkill_leave_nothing_listening_on_port(
    tmp_path: Path, sig: signal.Signals
) -> None:
    import socket
    import subprocess

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    listener_code = f"""
import os, signal, socket, sys, time
from pathlib import Path

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", {port}))
# The parent may signal the supervisor as soon as connect succeeds.
Path({str(tmp_path / "listener.pid")!r}).write_text(str(os.getpid()))
srv.listen(5)

def _stop(signum, frame):
    srv.close()
    sys.exit(0)

signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)
while True:
    time.sleep(0.05)
"""
    sup_code = f"""
import asyncio, sys
from pathlib import Path
from glm.config import Settings
from glm.ops.settings import OpsSettings
from glm.ops.supervisor import supervise

commands = {{
    "api": [sys.executable, "-c", {listener_code!r}],
}}
asyncio.run(
    supervise(
        commands,
        settings=Settings(shutdown_grace_seconds=1.0),
        options=OpsSettings(config_dir=Path({str(tmp_path)!r})),
    )
)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", sup_code],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        listening = False
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    listening = True
                    break
            except OSError:
                time.sleep(0.02)
        assert listening, f"Child never started listening on port {port}"

        os.kill(proc.pid, sig)
        proc.wait(timeout=5.0)

        listener_pid = int((tmp_path / "listener.pid").read_text().strip())
        # Wait briefly for child teardown, then verify nothing is listening on the port
        # and the child process is gone.
        closed = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not _pid_alive(listener_pid):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        pass
                except ConnectionRefusedError:
                    closed = True
                    break
            time.sleep(0.05)
        assert closed, f"Port {port} (pid {listener_pid}) still had a listener after {sig.name}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        pid_file = tmp_path / "listener.pid"
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)


async def test_shutdown_timers_are_ordered(tmp_path: Path) -> None:
    from glm.ops.service import Installation

    # Child needs slightly longer than shutdown_grace_seconds (0.15s > 0.1s),
    # which must succeed because supervisor waits shutdown_grace_seconds + 5s.
    slow_child = """
import os, signal, sys, time
from pathlib import Path

pid_dir = Path(sys.argv[1])
(pid_dir / "slow.pid").write_text(f"{os.getpid()}\\n{os.getpid()}\\n")
stopping = False
def _on_term(sig, frame):
    global stopping
    stopping = True
signal.signal(signal.SIGTERM, _on_term)
while not stopping:
    time.sleep(0.01)
time.sleep(0.25)
(pid_dir / "slow.graceful").write_text("done")
sys.exit(0)
"""
    stop = asyncio.Event()
    commands = {"worker": [sys.executable, "-c", slow_child, str(tmp_path)]}
    settings = Settings(shutdown_grace_seconds=0.1)
    options = OpsSettings(config_dir=tmp_path)
    task = asyncio.create_task(supervise(commands, stop=stop, settings=settings, options=options))
    await _wait_for_pids(tmp_path / "slow.pid")
    stop.set()
    rc = await asyncio.wait_for(task, timeout=5.0)
    assert rc == 0
    assert _has_file(tmp_path / "slow.graceful")

    inst = Installation(directory=tmp_path / "units", config=tmp_path / "cfg")
    units = inst.render()
    assert "TimeoutStopSec=30" in units["google-lm.service"]


async def test_worker_poll_continues_when_ops_heartbeat_fails(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db.sql import transaction
    from glm.dto import JsonObject
    from glm.jobs.context import JobContext
    from glm.jobs.worker import Worker
    from glm.store import jobs

    calls = 0

    async def broken_heartbeat(conn, worker_id: str) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("ops_worker table failure")

    monkeypatch.setattr("glm.jobs.worker.ops.heartbeat", broken_heartbeat)

    handled: list[str] = []

    async def handle_ping(ctx: JobContext, payload: JsonObject) -> JsonObject:
        handled.append(str(payload["msg"]))
        return {}

    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "test.ping", {"msg": "first"})
        await jobs.enqueue(conn, "test.ping", {"msg": "second"})

    db.registry.settings.notebook_concurrency = 1
    worker = Worker(db.registry)
    worker.handlers.clear()
    worker.handlers["test.ping"] = handle_ping
    try:
        started1 = await worker._poll_notebook("test", None)
        assert started1 == 1
        await asyncio.gather(*list(worker.tasks["test"]))
        started2 = await worker._poll_notebook("test", None)
        assert started2 == 1
        await asyncio.gather(*list(worker.tasks["test"]))
    finally:
        await worker.registry.close()

    assert handled == ["first", "second"]
    assert calls == 1


async def test_worker_heartbeat_releases_the_only_session_before_job_runs(db) -> None:
    from glm.db.registry import DatabaseRegistry
    from glm.db.sql import one, transaction
    from glm.dto import JsonObject
    from glm.jobs.context import JobContext
    from glm.jobs.worker import Worker
    from glm.store import jobs

    registry = DatabaseRegistry(db.registry.settings.model_copy(update={"pool_max": 1}))
    handled = asyncio.Event()

    async def handle(ctx: JobContext, payload: JsonObject) -> JsonObject:
        async with ctx.connection() as conn:
            assert await one(conn, "select 1 n from dual") == {"n": 1}
        handled.set()
        return {}

    worker = Worker(registry)
    worker.handlers.clear()
    worker.handlers["ops.pool-check"] = handle
    try:
        async with registry.connection("test") as conn, transaction(conn):
            await jobs.enqueue(conn, "ops.pool-check", {})
        pool = await registry.pool("test")
        async with asyncio.timeout(10):
            assert await worker.tick() == 1
            await handled.wait()
            await worker.drain()
        assert pool.busy == 0
        assert pool.opened == 1
        async with registry.connection("test") as conn:
            heartbeat = await one(conn, "select seen_at from ops_worker where singleton=1")
            assert heartbeat and heartbeat["seen_at"] is not None
        assert pool.busy == 0  # Idle poll/backoff owns no connection or transaction.
    finally:
        await worker.drain()
        await registry.close()
    assert pool.opened == 0
