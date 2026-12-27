"""Exercise upgrades of private service.env files, including overlapping writers."""

import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from glm.cli.main import app
from glm.ops import environment, service

KEY = "GLM_SESSION_SECRET"


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> service.Installation:
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(config))
    monkeypatch.delenv(KEY, raising=False)
    inst = service.Installation(config=config, directory=tmp_path / "units")
    monkeypatch.setattr(service, "Installation", lambda *_: inst)
    monkeypatch.setattr(inst, "control", lambda *_: None)

    async def ready(host: str, port: int) -> None:
        pass

    monkeypatch.setattr(service, "wait_api", ready)
    inst.env_file.write_bytes(b"# private\r\n")
    inst.env_file.chmod(0o600)
    return inst


async def test_two_refresh_processes_keep_one_key(installation: service.Installation) -> None:
    # Rendezvous before writing, then let both unprotected writers reach replace.
    # With serialization only the first writer needs to replace the file.
    program = """
import sys, time
from pathlib import Path
from glm.ops.service import Installation

def meet(stage, seconds):
    Path(stage + sys.argv[1]).touch()
    end = time.monotonic() + seconds
    while not Path(stage + sys.argv[2]).exists() and time.monotonic() < end:
        time.sleep(0.01)

replace = Path.replace
def delayed_replace(self, target):
    meet("replace", 1)
    return replace(self, target)

Path.replace = delayed_replace
meet("ready", 10)
Installation().refresh_environment()
"""
    path = installation.env_file

    async def refresh(first: str, second: str) -> int:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", program, first, second],
            cwd=path.parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=25,
            check=True,
        )
        return result.stdout.count("Added GLM_SESSION_SECRET")

    added = await asyncio.gather(refresh("a", "b"), refresh("b", "a"))
    assert sum(added) == 1
    assert path.read_bytes().count(b"GLM_SESSION_SECRET=") == 1
    assert bool(environment.read(path)[KEY])
    assert (path.parent / ".service.env.lock").stat().st_mode & 0o777 == 0o600


def test_refresh_repairs_duplicate_assignments(installation: service.Installation) -> None:
    path = installation.env_file
    # Text inside a multiline value is not an assignment.
    original = b'NOTE="first\r\nGLM_SESSION_SECRET=example\r\nlast"\r\n'
    last = secrets.token_urlsafe(48)
    effective = f'  {KEY} = "{last}"\r\n'.encode()
    path.write_bytes(original + b'GLM_SESSION_SECRET="old"\n' + effective)
    installation.refresh_environment()
    preserved = path.read_bytes() == original + effective
    assert preserved


@pytest.mark.parametrize("command", [["refresh", "--environment-only"], ["install"]])
def test_unwritable_configuration(
    installation: service.Installation, command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = installation.env_file
    # Enforce the same failure when CI runs as root.
    original = os.open

    def deny_write(file, flags, *args, **kwargs):
        if flags & os.O_CREAT and Path(file).parent == path.parent:
            raise PermissionError(13, "Permission denied", file)
        return original(file, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_write)
    result = CliRunner().invoke(app, ["service", *command])
    assert result.exit_code == 1
    assert len(result.output.splitlines()) == 1
    assert str(path) in result.stderr and "Permission denied" in result.stderr
    assert path.read_bytes() == b"# private\r\n"


@pytest.mark.parametrize("command", [["refresh", "--environment-only"], ["install"]])
@pytest.mark.parametrize("case", ["exported", "empty", "empty-exported"])
def test_cli_session_secret(
    installation: service.Installation,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    case: str,
) -> None:
    path = installation.env_file
    exported = secrets.token_urlsafe(48)
    if "exported" in case:
        monkeypatch.setenv(KEY, exported)
    if "empty" in case:
        path.write_bytes(b'# private\r\n GLM_SESSION_SECRET = ""\r\n')
    result = CliRunner().invoke(app, ["service", *command])
    assert result.exit_code == 0
    saved = environment.read(path)[KEY]
    valid = len(saved) == 64 and ("exported" not in case or saved == exported)
    assert valid
    assert path.read_bytes().count(KEY.encode()) == 1
    assert saved not in result.output
    if command[0] == "refresh":
        assert installation.directory and not installation.directory.exists()
