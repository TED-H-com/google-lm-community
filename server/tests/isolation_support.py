"""Private configuration isolation shared by pytest and local browser launchers.

Only directory entries and stat metadata are inspected in the real configuration
directory. Never open its files, including dev.env, to prepare a test run.
"""

import os
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path

REAL_CONFIG = Path.home() / ".config/google-lm"
PATHS = {
    "GLM_CONFIG_DIR": ".",
    "GLM_DATABASES_FILE": "databases.toml",
    "GLM_MODELS_FILE": "models.toml",
    "GLM_CHANNELS_FILE": "channels.toml",
    "GLM_CLOUD_CONFIG_DIR": "cloud",
    "GLM_OCI_CONFIG_FILE": "oci.config",
    "GLM_SPOOL_DIR": "spool",
    "GLM_CLI_TEMP_DIR": "cli-tmp",
    "GLM_MODEL_CACHE": "model-cache",
}
# These have no default path. Keep them disabled until a test explicitly opts in,
# rather than inheriting an operator's backup/credential/input/output locations.
OPTIONAL_PATHS = (
    "GLM_BACKUP_DIR",
    "GLM_ARCHIVE_PASSPHRASE_FILE",
    "GLM_BUILD_INFO_FILE",
    "GLM_MCP_FILE_ROOT",
)


def assert_private_path(path: Path, label: str, protected: Path = REAL_CONFIG) -> None:
    resolved = path.expanduser().resolve()
    if resolved.is_relative_to(protected):
        raise AssertionError(f"Configuration isolation: {label} points into {protected}")


def isolated_environment(root: Path, inherited: Mapping[str, str]) -> dict[str, str]:
    """Override even exported production paths; explicit test overrides come later."""
    assert_private_path(root, "test scratch directory")
    root.mkdir(parents=True, exist_ok=True)
    env = dict(inherited)
    env.update({key: str(root / relative) for key, relative in PATHS.items()})
    for key in OPTIONAL_PATHS:
        env.pop(key, None)
    # An existing empty file prevents Profiles.load() discovering paid API/CLI
    # adapters from the host environment when the models file is absent.
    for filename in ("models.toml", "channels.toml", "oci.config"):
        (root / filename).touch(exist_ok=True)
    # An explicitly supplied immutable model is safe to share read-only, but it
    # must not be a file in the operator's private configuration directory.
    if model := env.get("GLM_ONNX_MODEL_PATH"):
        assert_private_path(Path(model), "GLM_ONNX_MODEL_PATH")
    return env


def snapshot(root: Path) -> dict[str, tuple[int, int, int]]:
    """Names, types, sizes and nanosecond mtimes only; do not follow symlinks."""
    entries: dict[str, tuple[int, int, int]] = {}

    def visit(path: Path) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        entries[str(path.relative_to(root))] = (info.st_mode, info.st_size, info.st_mtime_ns)
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as children:
                for child in children:
                    visit(Path(child.path))

    visit(root)
    return entries


def assert_unchanged(root: Path, before: dict[str, tuple[int, int, int]]) -> None:
    after = snapshot(root)
    changed = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    if changed:
        raise AssertionError(
            f"Configuration isolation: real configuration changed under {root}: "
            + ", ".join(changed)
        )


@contextmanager
def isolated_process(root: Path) -> Iterator[None]:
    """Isolate this process and inherited subprocess environments, then audit metadata."""
    before = snapshot(REAL_CONFIG)
    original = dict(os.environ)
    env = isolated_environment(root, original)
    keys = (*PATHS, *OPTIONAL_PATHS)
    for key in keys:
        if key in env:
            os.environ[key] = env[key]
        else:
            os.environ.pop(key, None)
    try:
        yield
    finally:
        # environment.load() can add arbitrary keys without using monkeypatch.
        # Restore those too, so a fixture's service.env cannot affect later tests.
        os.environ.clear()
        os.environ.update(original)
        assert_unchanged(REAL_CONFIG, before)


# The live harness can stop three groups (20 s each) then retire four schemas.
SHUTDOWN_TIMEOUT = 150


def main() -> int:
    received = 0

    def interrupted(signum: int, _frame: object) -> None:
        # Do not raise through Popen or wait: the child owns its teardown.
        nonlocal received
        received = received or signum

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, interrupted)
    scratch = Path.home() / "agent-work/tmp/pytest"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="glm-config-", dir=scratch) as directory:
        with isolated_process(Path(directory)):
            with subprocess.Popen(sys.argv[1:], start_new_session=True) as child:
                while not received:
                    try:
                        return child.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        continue
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, received)
                try:
                    child.wait(timeout=SHUTDOWN_TIMEOUT)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                return 128 + received


if __name__ == "__main__":
    raise SystemExit(main())
