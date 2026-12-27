"""Two independently restarted process groups, with bounded shutdown and restart budgets."""

import asyncio
import logging
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path

from glm.config import Settings
from glm.ops.settings import OpsSettings

logger = logging.getLogger(__name__)


async def terminate(process: asyncio.subprocess.Process, grace: float) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        async with asyncio.timeout(grace):
            await process.wait()
    except TimeoutError:
        pass
    finally:
        # The leader can exit before its grandchildren; always close the entire group.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


def _child_preexec(parent_pid: int):
    def _preexec() -> None:
        os.setsid()
        if sys.platform == "linux":
            import ctypes

            # PR_SET_PDEATHSIG = 1: send SIGTERM to child if supervisor dies (even via SIGKILL).
            ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM, 0, 0, 0)
            if os.getppid() != parent_pid:
                os.kill(os.getpid(), signal.SIGTERM)

    return _preexec


async def supervise(
    commands: dict[str, list[str]] | None = None,
    *,
    stop: asyncio.Event | None = None,
    settings: Settings | None = None,
    options: OpsSettings | None = None,
) -> int:
    settings, options = settings or Settings(), options or OpsSettings()
    executable = str(Path(sys.executable).with_name("glm"))
    commands = commands or {"api": [executable, "serve"], "worker": [executable, "worker"]}
    stopping = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    if stop is None:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            loop.add_signal_handler(sig, stopping.set)
            installed.append(sig)
    failed = False
    parent_pid = os.getpid()

    async def part(name: str, command: list[str]) -> None:
        nonlocal failed
        restarts = 0
        while not stopping.is_set():
            started = time.monotonic()
            process = None
            waiter = None
            stopper = None
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.DEVNULL,
                    preexec_fn=_child_preexec(parent_pid),
                )
                logger.info("%s started pid=%s", name, process.pid)
                waiter = asyncio.create_task(process.wait())
                stopper = asyncio.create_task(stopping.wait())
                await asyncio.wait([waiter, stopper], return_when=asyncio.FIRST_COMPLETED)
                if stopping.is_set():
                    return
                logger.error("%s exited with status %s", name, process.returncode)
            except OSError as exc:
                logger.error("%s could not start (%s)", name, type(exc).__name__)
            finally:
                if process:
                    # Wait longer than the child's own shutdown_grace_seconds window (+5s)
                    # while staying shorter than the systemd unit's TimeoutStopSec (+10s).
                    await terminate(process, settings.shutdown_grace_seconds + 5)
                for task in (waiter, stopper):
                    if task:
                        task.cancel()
                if waiter:
                    await asyncio.gather(waiter, return_exceptions=True)
                if stopper:
                    await asyncio.gather(stopper, return_exceptions=True)
            if time.monotonic() - started >= options.supervisor_stable_seconds:
                restarts = 0
            if restarts >= options.supervisor_restarts:
                logger.error("%s exhausted its restart budget", name)
                failed = True
                stopping.set()
                return
            delay = min(30, options.supervisor_backoff_seconds * 2**restarts)
            restarts += 1
            logger.warning(
                "%s restarting in %.1f s (%s/%s)",
                name,
                delay,
                restarts,
                options.supervisor_restarts,
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), delay)

    try:
        await asyncio.gather(*(part(name, command) for name, command in commands.items()))
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
    return 1 if failed else 0
