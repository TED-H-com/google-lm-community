"""Real Oracle schemas with random harness-owned names and a live-session cleanup guard."""

import asyncio
import os
import secrets
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import oracledb
import pytest
from isolation_support import (
    REAL_CONFIG,
    assert_private_path,
    assert_unchanged,
    isolated_process,
    snapshot,
)
from pydantic_settings import BaseSettings

from glm.config import Settings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import Connection, error_code, execute, identifier, rows
from glm.ops import environment


@dataclass
class ConfigAudit:
    before: dict[str, tuple[int, int, int]]
    violations: list[str]


CONFIG_AUDIT = pytest.StashKey[ConfigAudit]()


def _guard_configuration(config: pytest.Config) -> None:
    # Before collection: module-level settings and child processes are isolated too.
    audit = ConfigAudit(snapshot(REAL_CONFIG), [])
    config.stash[CONFIG_AUDIT] = audit
    stack = ExitStack()
    config.add_cleanup(stack.close)
    scratch = Path.home() / "agent-work/tmp/pytest"
    scratch.mkdir(parents=True, exist_ok=True)
    directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="glm-pytest-", dir=scratch))
    stack.enter_context(isolated_process(Path(directory)))
    patch = stack.enter_context(pytest.MonkeyPatch.context())
    original_init = BaseSettings.__init__
    original_read = environment.read

    def check(value: object, label: str) -> None:
        try:
            if isinstance(value, Path):
                assert_private_path(value, label)
            elif isinstance(value, dict):
                for key, child in value.items():
                    check(child, f"{label}.{key}")
            elif isinstance(value, (list, tuple)):
                for child in value:
                    check(child, label)
        except AssertionError as exc:
            audit.violations.append(str(exc))
            raise

    def guarded_init(self: BaseSettings, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        for field, value in vars(self).items():
            check(value, f"{type(self).__name__}.{field}")

    def guarded_read(path: Path) -> dict[str, str]:
        check(path, "service environment")
        return original_read(path)

    patch.setattr(BaseSettings, "__init__", guarded_init)
    patch.setattr(environment, "read", guarded_read)


def pytest_sessionstart(session: pytest.Session) -> None:
    _guard_configuration(session.config)


def pytest_sessionfinish(session: pytest.Session) -> None:
    audit = session.config.stash[CONFIG_AUDIT]
    try:
        assert_unchanged(REAL_CONFIG, audit.before)
        assert not audit.violations, "\n".join(audit.violations)
    except AssertionError as exc:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_sep("!", str(exc), red=True)


def pytest_configure(config: pytest.Config) -> None:
    """Set worker routing before collection, including subprocesses using admin_args."""
    worker = getattr(config, "workerinput", None)
    if worker is None:
        return
    index = int(worker["workerid"].removeprefix("gw"))
    dsns = [dsn.strip() for dsn in os.getenv("GLM_TEST_ADMIN_DSNS", "").split(",")]
    if len(dsns) > 1:
        if not all(dsns):
            raise pytest.UsageError("GLM_TEST_ADMIN_DSNS contains an empty DSN")
        os.environ["GLM_TEST_ADMIN_DSN"] = dsns[index % len(dsns)]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if hasattr(config, "workerinput"):
        # Keep strict timing cases at the end of the parallel workload. The protocol
        # lock also protects them when work stealing changes their execution order.
        items.sort(key=lambda item: item.get_closest_marker("oracle_exclusive") is not None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    if not hasattr(item.config, "workerinput"):
        yield
        return
    from parallel_support import oracle_test_lock

    # Acquire before fixture setup and release after teardown, including DROP USER.
    # Ordinary tests run together; strict timing cases exclude the other test workers.
    with oracle_test_lock(
        Path(item.config.option.basetemp).parent,
        exclusive=item.get_closest_marker("oracle_exclusive") is not None,
    ):
        yield


@pytest.fixture(scope="session", autouse=True)
def _isolate_worker_resources(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    worker = getattr(pytestconfig, "workerinput", None)
    if worker is None:
        yield
        return
    from hypothesis.configuration import set_hypothesis_home_dir

    root = tmp_path_factory.mktemp("worker-resources")
    with pytest.MonkeyPatch.context() as patch:
        # Include non-DB tests and child processes, which need not request raw_db.
        for variable, directory in (
            ("GLM_SPOOL_DIR", "spool"),
            ("GLM_CLI_TEMP_DIR", "cli"),
            ("HYPOTHESIS_STORAGE_DIRECTORY", "hypothesis"),
            ("TMPDIR", "tmp"),
        ):
            path = root / directory
            path.mkdir()
            patch.setenv(variable, str(path))
        patch.setattr(tempfile, "tempdir", str(root / "tmp"))
        set_hypothesis_home_dir(root / "hypothesis")
        # Optional retained diagnostics must not overwrite another worker/run's output.
        for variable in (
            "GLM_PAGES_RUN_DIR",
            "GLM_CHANNEL_TRANSCRIPT",
            "GLM_ARCHIVE_TEST_SESSIONS",
        ):
            if destination := os.getenv(variable):
                path = Path(destination)
                directory = path if variable == "GLM_PAGES_RUN_DIR" else path.parent
                directory = directory / worker["testrunuid"] / worker["workerid"]
                directory.mkdir(parents=True, exist_ok=True)
                patch.setenv(
                    variable,
                    str(directory if variable == "GLM_PAGES_RUN_DIR" else directory / path.name),
                )
        try:
            yield
        finally:
            set_hypothesis_home_dir(None)


@dataclass
class Sandbox:
    registry: DatabaseRegistry
    config: DatabaseConfig
    path: Path
    slug: str = "test"

    def connection(self):
        return self.registry.connection(self.slug)


def admin_args() -> dict[str, str]:
    required = ["GLM_TEST_ADMIN_DSN", "GLM_TEST_ADMIN_USER", "GLM_TEST_ADMIN_PASSWORD"]
    if not all(os.getenv(k) for k in required):
        pytest.fail("Real Oracle credentials missing; run make dev-db and see dev/README.md")
    return dict(zip(["dsn", "user", "password"], (os.environ[k] for k in required), strict=True))


async def sweep_stale(
    conn: Connection, *, minimum_age_hours: float = 6, only_username: str | None = None
) -> list[str]:
    """Sweep only exact harness names; test overrides can narrow the sweep to one owned schema."""
    stale = await rows(
        conn,
        """select username from dba_users
        where regexp_like(username, '^GLMT_[0-9A-F]{24}$')
        and created <= sysdate-:hours/24 and (:username is null or username=:username)
        and not exists (select 1 from v$session s where s.username=dba_users.username)""",
        {"hours": minimum_age_hours, "username": only_username},
    )
    dropped = []
    for row in stale:
        try:
            await execute(conn, f"drop user {identifier(row['username'])} cascade")
            dropped.append(row["username"])
        except Exception as exc:
            # A concurrent reaper won, or a session appeared after the candidate query.
            if error_code(exc) not in {1918, 1940}:
                raise
    return dropped


# Schemas are dropped by their owning fixture; never sweep other tasks' schemas.


@pytest.fixture(autouse=True)
def _isolate_config_dir(
    tmp_path_factory: pytest.TempPathFactory,
    pytestconfig: pytest.Config,
) -> Iterator[None]:
    root = tmp_path_factory.mktemp("glm-config")
    audit = pytestconfig.stash[CONFIG_AUDIT]
    start = len(audit.violations)
    with isolated_process(root):
        yield
    # A caught construction error is still an isolation failure for this test.
    assert not audit.violations[start:], "\n".join(audit.violations[start:])


@pytest.fixture
def monkeypatch(_isolate_config_dir: None) -> Iterator[pytest.MonkeyPatch]:
    # Undo test-specific patches before restoring the entire original environment.
    # Otherwise a patch made after environment.load() could resurrect a leaked key.
    with pytest.MonkeyPatch.context() as patch:
        yield patch


@pytest.fixture
async def raw_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sandbox]:
    monkeypatch.setenv("GLM_SPOOL_DIR", str(tmp_path / "spool"))
    name = "GLMT_" + secrets.token_hex(12).upper()
    password_env = "GLM_SCHEMA_PASSWORD_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(password_env, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=admin_args()["dsn"], user=name, password_env=password_env)
    path = tmp_path / "databases.toml"
    path.write_text(
        f'[databases.test]\ndsn = "{config.dsn}"\nuser = "{name}"\n'
        f'password_env = "{password_env}"\nquota_gb = 20\n'
    )
    registry = DatabaseRegistry(Settings(databases_file=path, probe_timeout=3, lease_seconds=3))
    try:
        await bootstrap(config, admin_args()["user"], admin_args()["password"])
        # Keep a real session alive even when the application pool is idle or closed.
        async with oracledb.connect_async(**config.connect_args()):
            yield Sandbox(registry, config, path)
    finally:
        try:
            await registry.close()
        finally:
            async with oracledb.connect_async(**admin_args()) as conn:
                for attempt in range(100):
                    try:
                        await execute(conn, f"drop user {identifier(name)} cascade")
                        break
                    except Exception as exc:
                        # Timed-out Oracle calls may finish server-side after socket closure.
                        if error_code(exc) != 1940 or attempt == 99:
                            raise
                        await asyncio.sleep(0.1)


@pytest.fixture
async def db(raw_db: Sandbox) -> Sandbox:
    await initialize(raw_db.registry, raw_db.slug, "測試 notebook", "fake")
    return raw_db


@pytest.fixture
async def conn(db: Sandbox) -> AsyncIterator[Connection]:
    async with db.connection() as connection:
        yield connection


def present[T](value: T | None) -> T:
    assert value is not None
    return value
