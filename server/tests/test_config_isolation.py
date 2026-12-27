import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from isolation_support import (
    OPTIONAL_PATHS,
    PATHS,
    REAL_CONFIG,
    assert_private_path,
    assert_unchanged,
    isolated_environment,
    isolated_process,
    snapshot,
)
from pydantic_settings import BaseSettings

import glm
from glm.llm.profiles import Profiles
from glm.ops import environment


def test_all_settings_are_isolated() -> None:
    """Discover new settings modules too; the construction guard checks every Path."""
    package = Path(glm.__file__).parent
    files = [package / "config.py", *package.rglob("settings.py")]
    classes: set[type[BaseSettings]] = set()
    for path in files:
        module = importlib.import_module(
            "glm." + ".".join(path.relative_to(package).with_suffix("").parts)
        )
        for item in vars(module).values():
            if (
                isinstance(item, type)
                and issubclass(item, BaseSettings)
                and item is not BaseSettings
            ):
                classes.add(item)
    assert len(classes) >= 16
    for cls in classes:
        cls()
    for key in PATHS:
        assert_private_path(Path(os.environ[key]), key)
    assert all(key not in os.environ for key in OPTIONAL_PATHS)
    profiles = Profiles()
    profiles.load()
    assert profiles.profiles == {}  # No implicit discovery of host paid API/CLI adapters.
    environment.load()  # Must consult only the disposable, initially absent service.env.


def test_test_specific_files_still_override_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.config import Settings
    from glm.llm.settings import ModelSettings

    registry = tmp_path / "my-notebook.toml"
    models = tmp_path / "my-models.toml"
    monkeypatch.setenv("GLM_DATABASES_FILE", str(registry))
    monkeypatch.setenv("GLM_MODELS_FILE", str(models))
    assert Settings().databases_file == registry
    assert ModelSettings().models_file == models


def test_exported_operator_paths_are_replaced(tmp_path: Path) -> None:
    inherited = {key: str(REAL_CONFIG / "never-open-this") for key in (*PATHS, *OPTIONAL_PATHS)}
    env = isolated_environment(tmp_path, inherited)
    assert all(Path(env[key]).is_relative_to(tmp_path) for key in PATHS)
    assert all(key not in env for key in OPTIONAL_PATHS)
    assert env["GLM_CONFIG_DIR"] == str(tmp_path)


def test_service_environment_changes_do_not_leak(tmp_path: Path) -> None:
    before = dict(os.environ)
    with isolated_process(tmp_path):
        (tmp_path / "service.env").write_text('GLM_PUBLIC_URL="https://fixture.example"\n')
        os.environ.pop("GLM_PUBLIC_URL", None)
        environment.load()
        assert os.environ["GLM_PUBLIC_URL"] == "https://fixture.example"
        os.environ["NON_GLM_FIXTURE_VARIABLE"] = "also restored"
    assert dict(os.environ) == before


@pytest.mark.parametrize("change", ["create", "resize", "mtime", "delete"])
def test_metadata_guard_detects_changes_without_reading_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    private = tmp_path / "private"
    private.mkdir()
    file = private / "secret"
    file.write_bytes(b"never read")
    before = snapshot(private)
    assert_unchanged(private, before)
    if change == "create":
        (private / "new").touch()
    elif change == "resize":
        file.write_bytes(b"changed length")
    elif change == "mtime":
        info = file.stat()
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
    else:
        file.unlink()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("The metadata guard must not open file contents")

    monkeypatch.setattr(Path, "open", forbidden)
    with pytest.raises(AssertionError, match="real configuration changed"):
        assert_unchanged(private, before)


def test_metadata_guard_does_not_follow_symlinks(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (private / "linked").symlink_to(outside, target_is_directory=True)
    before = snapshot(private)
    (outside / "not-listed").touch()
    assert_unchanged(private, before)
    assert set(before) == {".", "linked"}


def test_session_metadata_violation_fails_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import conftest

    audit = conftest.ConfigAudit(snapshot(tmp_path), [])
    (tmp_path / "unexpected").touch()
    monkeypatch.setattr(conftest, "REAL_CONFIG", tmp_path)
    session = SimpleNamespace(
        config=SimpleNamespace(
            stash={conftest.CONFIG_AUDIT: audit},
            pluginmanager=SimpleNamespace(get_plugin=lambda name: None),
        ),
        exitstatus=pytest.ExitCode.OK,
    )
    conftest.pytest_sessionfinish(session)  # type: ignore[arg-type]
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_launcher_isolates_subprocess_before_environment_load() -> None:
    script = Path(__file__).with_name("isolation_support.py")
    code = """
import json, os
from glm.ops.environment import load
from glm.config import Settings
from glm.llm.profiles import Profiles
from glm.cloud.settings import CloudSettings
load()
profiles = Profiles()
profiles.load()
assert not profiles.profiles
print(json.dumps([str(Settings().databases_file), str(CloudSettings().cloud_config_dir),
                 os.environ['GLM_CONFIG_DIR']]))
"""
    inherited = {**os.environ, **{key: str(REAL_CONFIG / "never-open-this") for key in PATHS}}
    result = subprocess.run(
        [sys.executable, str(script), sys.executable, "-c", code],
        env=inherited,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    for value in json.loads(result.stdout):
        assert_private_path(Path(value), "subprocess")
        assert not Path(value).exists()  # Wrapper removes its owned scratch tree.
