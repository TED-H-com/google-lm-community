"""Cancel the actual isolation launcher and browser harness with local stand-ins."""

import asyncio
import importlib.util
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import Any

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[2]
ISOLATION = ROOT / "server/tests/isolation_support.py"
HARNESS = ROOT / "web/scripts/e2e-live.py"

# A short-lived command leaves a stubborn group member. The installed supervisor
# gets a chance to drain, but leaves a worker in a separate session like glm up.
STAND_IN = """
import os, signal, subprocess, sys, time
from pathlib import Path

root = Path(__file__).parent
role = sys.argv[1]
if role in ("grandchild", "worker"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (root / f"{role}.pid").write_text(str(os.getpid()))
    time.sleep(60)
elif role == "leader":
    subprocess.Popen([sys.executable, __file__, "grandchild"])
    while not (root / "grandchild.pid").exists():
        time.sleep(0.01)
elif role == "up":
    def drain(*_):
        (root / "stopping").touch()
        time.sleep(0.4)
        (root / "drained").touch()
        sys.exit(0)
    signal.signal(signal.SIGTERM, drain)
    (root / "up.pid").write_text(str(os.getpid()))
    subprocess.Popen([sys.executable, __file__, "worker"], start_new_session=True)
    time.sleep(60)
"""


def load_live() -> ModuleType:
    spec = importlib.util.spec_from_file_location("live", HARNESS)
    assert spec and spec.loader
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    return live


async def exercise(root: Path) -> None:
    live = load_live()
    command = live.command

    # Divert the initial build into the installed path before any schema is created.
    async def stand_ins(*args: str, env: dict[str, str], deadline_seconds: int) -> None:
        assert args == ("make", "web")
        await command(str(root / "glm"), "leader", env=env)
        # Wait in the readiness probe. No browser, package, or listening server is needed.
        env["GLM_E2E_BASE_URL"] = "http://127.0.0.1:" + str(port)
        await live.installed_smoke(root / "glm", env, root, port)
        raise AssertionError("Expected cancellation")

    port = live.reserve_port()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(live, "command", stand_ins)
        (root / "harness.pid").write_text(str(os.getpid()))
        await live.main()


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not (path.exists() and (path.suffix != ".pid" or path.stat().st_size)):
        if time.monotonic() >= deadline:
            raise TimeoutError(path.name)
        time.sleep(0.02)


def survivors(root: Path) -> dict[str, int]:
    alive = {}
    for file in root.glob("*.pid"):
        if value := file.read_text():
            pid = int(value)
            with suppress(psutil.NoSuchProcess):
                # Orphan reaping by PID 1 can lag process exit.
                if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                    alive[file.stem] = pid
    return alive


@pytest.mark.parametrize("repeat", [False, True], ids=["launcher-term", "double-signal"])
def test_cancel_live_tree(tmp_path: Path, repeat: bool) -> None:
    executable = tmp_path / "glm"
    executable.write_text(f"#!{sys.executable}\n{STAND_IN}")
    executable.chmod(0o700)
    # The package probe just needs the path of a nonempty index.
    probe = tmp_path / "python"
    probe.write_text(f"#!{sys.executable}\nprint(__file__)\n")
    probe.chmod(0o700)
    env = dict(os.environ)
    env.pop("GLM_E2E_INSTALLED_GLM", None)
    env.update(GLM_TEST_ADMIN_DSN="", GLM_TEST_ADMIN_USER="", GLM_TEST_ADMIN_PASSWORD="")
    if base := env.get("GLM_PORT"):
        env["GLM_PORT"] = str(int(base) + (7 if repeat else 6))
    with subprocess.Popen(
        [sys.executable, str(ISOLATION), sys.executable, __file__, str(tmp_path)],
        env=env,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    ) as launcher:
        try:
            wait_for(tmp_path / "worker.pid")
            if repeat:
                harness = int((tmp_path / "harness.pid").read_text())
                os.kill(harness, signal.SIGINT)
                wait_for(tmp_path / "stopping")
                os.kill(harness, signal.SIGTERM)
            else:
                launcher.terminate()
            code = launcher.wait(timeout=35)
            time.sleep(2)
            assert not survivors(tmp_path)
            assert (tmp_path / "drained").exists()
            assert code == (1 if repeat else 128 + signal.SIGTERM)
        finally:
            if launcher.poll() is None:
                launcher.kill()
            for pid in survivors(tmp_path).values():
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


async def test_cancel_between_fork_and_return(monkeypatch: pytest.MonkeyPatch) -> None:
    live = load_live()
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    release = asyncio.Event()
    children: list[asyncio.subprocess.Process] = []

    async def delay_return(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        child = await spawn(*args, **kwargs)
        children.append(child)
        started.set()
        await release.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delay_return)
    command = asyncio.create_task(
        live.command(sys.executable, "-c", "import time; time.sleep(60)", env=dict(os.environ))
    )
    try:
        async with asyncio.timeout(10):
            await started.wait()
            command.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await command
            assert children[0].returncode is not None
    finally:
        release.set()
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)
        for child in children:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()


if __name__ == "__main__":
    asyncio.run(exercise(Path(sys.argv[1])))
