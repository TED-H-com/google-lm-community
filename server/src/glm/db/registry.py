"""Hot-reloaded notebook registry and one small session pool per database (including mTLS).

Wallet entries pass config_dir/wallet_location to python-oracledb, with the optional
wallet password resolved from its environment variable or private file.
Wallets never enter a notebook.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import tomllib
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, cast

import oracledb
from pydantic import BaseModel, Field, SecretStr, model_validator

from glm.asyncio_tools import cancel_tasks, protected
from glm.cloud.models import CloudConnection
from glm.config import Settings
from glm.db import events
from glm.db.budget import budget
from glm.db.migrations import discover
from glm.db.pool import PoolRetired, SessionPool
from glm.db.session import SafeConnection
from glm.db.sql import Connection, _causes, error_code, one, public_database_error, rows
from glm.dto import DatabaseInfo
from glm.store import archive_fence


class MissingNotebookConfiguration(Exception):
    """A notebook's configured credentials cannot be resolved."""

    def __init__(self, variable: str) -> None:
        self.variable = variable
        super().__init__("Notebook configuration is unavailable")


class SecretFileDecodeError(MissingNotebookConfiguration, OSError):
    """A password file or wallet password file is not valid UTF-8."""

    def __init__(self, setting: str) -> None:
        super().__init__(setting)
        self.args = (f"Could not read {setting}: file is not valid UTF-8",)


def _required_env(variable: str) -> str:
    try:
        return os.environ[variable]
    except KeyError:
        logging.getLogger(__name__).warning(
            "Notebook configuration variable is unset: %s", variable
        )
        raise MissingNotebookConfiguration(variable) from None


def _read_secret_file(path: str, setting: str) -> str:
    try:
        return Path(path).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        logging.getLogger(__name__).warning("Notebook credential file is not UTF-8: %s", path)
        raise SecretFileDecodeError(setting) from None
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Notebook credential file is unavailable: %s (%s)", path, type(exc).__name__
        )
        raise MissingNotebookConfiguration(setting) from None


class DatabaseConfig(BaseModel):
    federation: Literal["default", "on_request"] = "default"
    dsn: str
    user: str
    password_env: str | None = None
    password_file: str | None = None
    password: SecretStr | None = None
    wallet_dir: str = ""
    wallet_password_env: str = ""
    wallet_password_file: str | None = None
    cloud: CloudConnection | None = None
    quota_gb: float = Field(default=20, gt=0)

    @model_validator(mode="after")
    def one_password(self) -> DatabaseConfig:
        if self.wallet_password_env and self.wallet_password_file:
            raise ValueError("Specify only one wallet password source")
        if sum(bool(x) for x in (self.password_env, self.password_file, self.password)) != 1:
            raise ValueError("Specify exactly one password_env, password_file or password")
        return self

    def secret(self) -> str:
        if self.password_env:
            return _required_env(self.password_env)
        if self.password_file:
            return _read_secret_file(self.password_file, "password_file")
        assert self.password is not None
        return self.password.get_secret_value()

    def connect_args(self) -> dict[str, object]:
        args: dict[str, object] = {"dsn": self.dsn, "user": self.user, "password": self.secret()}
        if self.wallet_dir:
            directory = str(Path(self.wallet_dir).expanduser())
            args.update(config_dir=directory, wallet_location=directory)
            if self.wallet_password_env:
                args["wallet_password"] = _required_env(self.wallet_password_env)
            elif self.wallet_password_file:
                args["wallet_password"] = _read_secret_file(
                    self.wallet_password_file, "wallet_password_file"
                )
        return args


type _BootstrapStamp = tuple[int, int, int, int, int]


def _bootstrap_stamp(stat: os.stat_result) -> _BootstrapStamp:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_bootstrap(path: Path) -> tuple[_BootstrapStamp | None, dict[str, DatabaseConfig]]:
    try:
        file = path.open("rb")
    except FileNotFoundError:
        return None, {}
    with file:
        # A replacement during parsing must be seen by the very next call.
        stamp = _bootstrap_stamp(os.fstat(file.fileno()))
        data = tomllib.load(file)
    return stamp, {
        k: DatabaseConfig.model_validate(v) for k, v in data.get("databases", {}).items()
    }


def _file_stamp(name: str | None) -> tuple[object, ...] | None:
    if not name:
        return None
    path = Path(name).expanduser()
    try:
        stat = path.stat()
    except OSError:
        return (str(path), None)
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _secret_stamp(value: str | None) -> bytes | None:
    return hashlib.sha256(value.encode()).digest() if value is not None else None


def _database_key(config: DatabaseConfig) -> tuple[str, str]:
    return config.dsn, config.user.upper()


CREDENTIAL_REFUSAL_CODES = {1005, 1017, 28000, 28001}
CREDENTIAL_REFUSAL_TTL_SECONDS = 900.0


def _credential_refusal_code(exc: BaseException) -> int:
    if isinstance(exc, oracledb.DatabaseError):
        code = error_code(exc)
        if code in CREDENTIAL_REFUSAL_CODES:
            return code
    return 0


def _credential_refusal_error(code: int) -> oracledb.DatabaseError:
    return oracledb.DatabaseError(oracledb._Error(f"ORA-{code:05d}: logon denied", code=code))


def _probe_failure_kind(exc: BaseException) -> tuple[str, str]:
    code = ""
    for current in _causes(exc):
        first = current.args[0] if current.args else None
        full_code = getattr(first, "full_code", "")
        if isinstance(full_code, str) and full_code:
            code = full_code
            break
        numeric = error_code(current) if isinstance(current, Exception) else 0
        if isinstance(numeric, int) and numeric > 0:
            code = f"ORA-{numeric:05d}"
            break
        if isinstance(current, oracledb.Error):
            match = re.search(r"\b(?:ORA|DPY|DPI)-\d+\b", str(current))
            if match:
                code = match.group(0)
                break
    return type(exc).__name__, code


# One bound for a notebook fan-out. A stopped database is ordinary and must not hold the others.
LIST_DEADLINE_SECONDS = 30.0


def request_deadline() -> float:
    return asyncio.get_running_loop().time() + max(0.0, LIST_DEADLINE_SECONDS)


async def finish_within[T](
    tasks: dict[str, asyncio.Task[T]], *, deadline: float | None = None
) -> set[asyncio.Task[T]]:
    """Wait `LIST_DEADLINE_SECONDS` for every task, then cancel what is still running."""
    pending: set[asyncio.Task[T]] = set()
    deadline = request_deadline() if deadline is None else deadline
    try:
        if tasks:
            _, pending = await asyncio.wait(
                set(tasks.values()), timeout=max(0.0, deadline - asyncio.get_running_loop().time())
            )
    finally:
        still = await cancel_tasks(tasks.values(), slugs=tasks.keys())
    return pending | still


async def entries_within(registry: DatabaseRegistry, deadline: float) -> dict[str, DatabaseConfig]:
    task = asyncio.create_task(registry.entries(), name="glm-registry-lookup")
    pending = await finish_within({"registry": task}, deadline=deadline)
    if _unfinished(task, pending):
        return {}
    return task.result()


def _unfinished[T](task: asyncio.Task[T], still: set[asyncio.Task[T]]) -> bool:
    return task in still or not task.done() or task.cancelled()


async def _notebook_identity(conn: Connection) -> str | None:
    try:
        row = await one(conn, "select id from notebook")
    except Exception as exc:
        if error_code(exc) != 942:
            raise
        return None
    return str(row["id"]) if row else None


class DatabaseRegistry:
    """Owns pools. Use ``connection(slug)`` and explicitly commit writes; close at shutdown."""

    def __init__(self, settings: Settings | None = None) -> None:
        if settings is None:
            settings = Settings()
            settings = settings.model_copy(update={"pool_max": settings.client_pool_max})
        self.settings = settings
        self._stamp: _BootstrapStamp | None = None
        self._reload_version = 0
        self._entries: dict[str, DatabaseConfig] = {}
        self._loaded: dict[str, DatabaseConfig] = {}
        self._signatures: dict[str, tuple[object, ...]] = {}
        self._pools: dict[str, SessionPool] = {}
        self._retired: list[SessionPool] = []
        self._background: set[asyncio.Task[Any]] = set()
        self._closing: set[asyncio.Task[None]] = set()
        self._pruning: set[SessionPool] = set()
        self._draining_keys: dict[tuple[str, str], set[asyncio.Task[None]]] = defaultdict(set)
        self._draining_slugs: dict[str, set[asyncio.Task[None]]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self.clock: Callable[[], float] = lambda: time.monotonic()
        self._readiness: dict[str, tuple[float, DatabaseInfo]] = {}
        self._cloud_readiness: dict[str, tuple[float, tuple[str, str]]] = {}
        self._credential_refusals: dict[str, tuple[float, tuple[object, ...], int]] = {}
        self._credential_stamps: dict[str, tuple[object, ...]] = {}
        self._probe_failures: dict[str, tuple[str, str]] = {}
        self._listing_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._probe_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._generation: dict[str, int] = defaultdict(int)
        self._archive_epochs: dict[tuple[str, str], str | None] = {}
        events.subscribe(self._on_event)

    def _discard_readiness(self, slug: str) -> None:
        self._readiness.pop(slug, None)
        self._cloud_readiness.pop(slug, None)
        self._generation[slug] += 1

    def invalidate(self, slug: str) -> None:
        """Discard readiness after lifecycle changes, registry reload or DB errors."""
        self._discard_readiness(slug)
        self._credential_refusals.pop(slug, None)

    def _log_probe_failure(self, slug: str, exc: Exception) -> None:
        kind = _probe_failure_kind(exc)
        logger = logging.getLogger(__name__)
        if self._probe_failures.get(slug) != kind:
            self._probe_failures[slug] = kind
            logger.warning("Notebook probe failed: %s", slug, exc_info=exc)
        else:
            detail = f"{kind[0]}, {kind[1]}" if kind[1] else kind[0]
            logger.debug("Notebook probe failed: %s (%s)", slug, detail)

    def _log_probe_recovery(self, slug: str) -> None:
        if self._probe_failures.pop(slug, None) is not None:
            logging.getLogger(__name__).info("Notebook %s answers again", slug)

    def generation(self, slug: str) -> int:
        return self._generation[slug]

    def has_open_sessions(self, slug: str) -> bool:
        pool = self._pools.get(slug)
        return pool is not None and getattr(pool, "opened", 0) > 0

    def _on_event(self, event: events.Event, database: events.DatabaseKey) -> None:
        if event == "schema":
            for slug, config in self._entries.items():
                if (config.dsn, config.user.upper()) == database:
                    self.invalidate(slug)

    async def _session_init(self, conn: Connection) -> None:
        from glm.store.archive_fence import initialize_session

        # Once for each new session, before anybody is lent it. The notebook id
        # rides in that same block so duplicate detection does not open a second trip.
        conn.call_timeout = int(self.settings.query_timeout * 1000)
        generation, notebook_id = await initialize_session(conn)
        self._archive_epochs[(conn.dsn, conn.username)] = generation
        identify = cast(SafeConnection, conn).budget_identify
        if notebook_id and identify:
            identify(notebook_id)

    def _connection_signature(self, config: DatabaseConfig) -> tuple[object, ...]:
        # Identity is the registry file's connection, not the live value of an environment
        # variable (A3: DSN, user, password-file stamp, wallet, pool size).
        directory = Path(config.wallet_dir).expanduser() if config.wallet_dir else None
        return (
            _database_key(config),
            config.password_env,
            _secret_stamp(config.password.get_secret_value()) if config.password else None,
            _file_stamp(config.password_file),
            str(directory) if directory else None,
            tuple(
                _file_stamp(str(directory / name))
                for name in ("ewallet.pem", "ewallet.p12", "cwallet.sso", "tnsnames.ora")
            )
            if directory
            else (),
            config.wallet_password_env,
            _file_stamp(config.wallet_password_file),
            self.settings.pool_max,
        )

    def _connection_settings(
        self, config: DatabaseConfig
    ) -> tuple[dict[str, object], tuple[object, ...]]:
        return config.connect_args(), self._connection_signature(config)

    def _credential_stamp(
        self, signature: tuple[object, ...], arguments: dict[str, object]
    ) -> tuple[object, ...]:
        password = arguments.get("password")
        wallet_password = arguments.get("wallet_password")
        return (
            signature,
            _secret_stamp(password if isinstance(password, str) else None),
            _secret_stamp(wallet_password if isinstance(wallet_password, str) else None),
        )

    def _remember_credential_refusal(
        self, slug: str, credential_stamp: tuple[object, ...], code: int
    ) -> None:
        self._credential_refusals[slug] = (
            self.clock() + CREDENTIAL_REFUSAL_TTL_SECONDS,
            credential_stamp,
            code,
        )

    def _raise_if_credential_refused(
        self, slug: str, credential_stamp: tuple[object, ...] | None = None
    ) -> None:
        refusal = self._credential_refusals.get(slug)
        if refusal is None:
            return
        expires_at, refused_stamp, code = refusal
        if (
            credential_stamp is not None and refused_stamp != credential_stamp
        ) or self.clock() >= expires_at:
            self.invalidate(slug)
            return
        raise _credential_refusal_error(code)

    def _start_retirement(self, pool: SessionPool, *, replacing: bool = True) -> None:
        if pool in self._retired:
            return
        slugs = [slug for slug, current in self._pools.items() if current is pool]
        keys = {
            _database_key(self._loaded[slug] if slug in self._loaded else self._entries[slug])
            for slug in slugs
            if slug in self._loaded or slug in self._entries
        }
        pool.retire(replacing=replacing)
        self._retired.append(pool)

        async def drain() -> None:
            try:
                async with asyncio.timeout(self.settings.pool_retire_grace_seconds):
                    await pool.wait_empty()
            except TimeoutError:
                await pool.close()
                await pool.wait_empty()

        task = asyncio.create_task(drain(), name="glm-pool-drain")
        self._closing.add(task)
        for slug in slugs:
            self._draining_slugs[slug].add(task)
            self._pools.pop(slug, None)
        for key in keys:
            self._draining_keys[key].add(task)

        def ended(done: asyncio.Task[None]) -> None:
            self._close_ended(done)
            if not done.cancelled() and done.exception() is None:
                self._retired.remove(pool)
                for slug in slugs:
                    self._draining_slugs[slug].discard(done)
                for key in keys:
                    self._draining_keys[key].discard(done)

        task.add_done_callback(ended)

    def _registry_version(self) -> int:
        return self._reload_version

    def _read_entries(
        self,
        previous: _BootstrapStamp | None,
        entries: dict[str, DatabaseConfig],
        loaded: dict[str, DatabaseConfig],
    ) -> tuple[
        _BootstrapStamp | None,
        dict[str, DatabaseConfig],
        dict[str, DatabaseConfig],
        dict[str, tuple[object, ...]],
    ]:
        path = self.settings.databases_file.expanduser()
        try:
            stamp = _bootstrap_stamp(path.stat())
        except FileNotFoundError:
            stamp = None
        # Keep the connection captured at the last reload. An in-memory edit of an entry
        # is not a new DSN or user, and must not retire the pool that is already open.
        if stamp != previous:
            stamp, entries = _read_bootstrap(path)
            loaded = {slug: config.model_copy(deep=True) for slug, config in entries.items()}
        signatures = {slug: self._connection_signature(loaded[slug]) for slug in entries}
        return stamp, entries, loaded, signatures

    async def entries(self) -> dict[str, DatabaseConfig]:
        from glm.archive.fence import epochs

        epochs()  # Share admission with child tasks that fan out across notebooks.
        while True:
            version = self._reload_version
            # File stamps (including wallet and password files) can block too.
            snapshot = await asyncio.to_thread(
                self._read_entries, self._stamp, self._entries, self._loaded
            )
            async with self._lock:
                # A slower reader must not undo a reload or a credential rotation.
                if version == self._reload_version:
                    return self._apply_entries(*snapshot)

    def _apply_entries(
        self,
        stamp: _BootstrapStamp | None,
        entries: dict[str, DatabaseConfig],
        loaded: dict[str, DatabaseConfig],
        signatures: dict[str, tuple[object, ...]],
    ) -> dict[str, DatabaseConfig]:
        if stamp != self._stamp or signatures != self._signatures:
            self._reload_version += 1
        retiring: set[SessionPool] = set()
        for slug in self._entries.keys() | entries.keys():
            if entries.get(slug) != self._entries.get(slug) or (
                slug in self._signatures
                and slug in signatures
                and self._signatures[slug] != signatures[slug]
            ):
                self.invalidate(slug)
                self._probe_failures.pop(slug, None)
            pool = self._pools.get(slug)
            if pool is None:
                continue
            if slug in signatures and self._signatures.get(slug) != signatures[slug]:
                retiring.add(pool)
            elif slug not in entries and not any(
                _database_key(config) == _database_key(self._loaded.get(slug, self._entries[slug]))
                for config in entries.values()
            ):
                retiring.add(pool)
        for pool in retiring:
            self._start_retirement(pool)
        for slug in self._pools.keys() - entries.keys():
            self._pools.pop(slug)
        self._entries, self._loaded, self._signatures, self._stamp = (
            entries,
            loaded,
            signatures,
            stamp,
        )
        return self._entries.copy()

    async def pool(self, slug: str) -> SessionPool:
        while True:
            version = self._registry_version()
            entries = await self.entries()
            if version != self._registry_version():
                continue
            if slug not in entries:
                raise KeyError(slug)
            config = self._loaded.get(slug, entries[slug])
            if config.password_file or config.wallet_dir or config.wallet_password_file:
                arguments, signature = await asyncio.to_thread(self._connection_settings, config)
                if signature != self._signatures.get(slug, signature):
                    continue  # A file changed during the read. Retire the old pool first.
            else:
                arguments, signature = self._connection_settings(config)
            await self._lock.acquire()
            if version == self._registry_version():
                break
            self._lock.release()
        try:
            credential_stamp = self._credential_stamp(signature, arguments)
            previous_stamp = self._credential_stamps.get(slug)
            self._credential_stamps[slug] = credential_stamp
            if previous_stamp is not None and previous_stamp != credential_stamp:
                self._probe_failures.pop(slug, None)
            refusal = self._credential_refusals.get(slug)
            if refusal is not None and (
                refusal[1] != credential_stamp or self.clock() >= refusal[0]
            ):
                self.invalidate(slug)
            key = _database_key(config)
            aliases = [
                name
                for name in entries
                if _database_key(self._loaded.get(name, entries[name])) == key
            ]
            # Snapshot only aliases with the same verified connection settings.
            # SingleNotebookRegistry delegates entries() and has no local signatures.
            matching = [
                name for name in aliases if name == slug or self._signatures.get(name) == signature
            ]
            established = next(
                (name for name in aliases if name in self._pools and self._pools[name].has_opened),
                None,
            )
            if established is not None:
                if established not in matching:
                    unopened = self._pools.get(slug)
                    if unopened is not None and not unopened.has_opened:
                        for name in [
                            name for name, item in self._pools.items() if item is unopened
                        ]:
                            self._pools.pop(name, None)
                        if unopened.vacant:
                            unopened.retire()
                            self._schedule_close(unopened)
                    logging.getLogger(__name__).warning(
                        "Notebook %s names the same database as %s with other credentials",
                        slug,
                        established,
                    )
                    raise MissingNotebookConfiguration(slug)
                self._pools[slug] = self._pools[established]
                return self._pools[slug]
            if slug not in self._pools:
                existing = next((name for name in matching if name in self._pools), None)
                if existing is not None:
                    self._pools[slug] = self._pools[existing]
                    return self._pools[slug]
                timeout = self.settings.connect_timeout
                maximum = self.settings.pool_max
                barriers = set(self._draining_keys[key])
                for name in aliases:
                    barriers.update(self._draining_slugs[name])

                async def connect(*, auxiliary: bool = False) -> SafeConnection:
                    self._raise_if_credential_refused(slug, credential_stamp)
                    if barriers:
                        await asyncio.gather(*(asyncio.shield(task) for task in barriers))
                    lease = None if auxiliary else await budget.acquire(signature, maximum)
                    try:
                        conn = cast(
                            SafeConnection,
                            await oracledb.connect_async(
                                conn_class=SafeConnection,
                                tcp_connect_timeout=timeout,
                                retry_count=0,
                                **cast(dict, arguments),
                            ),
                        )
                    except BaseException as exc:
                        if lease is not None:
                            lease.release()
                        code = _credential_refusal_code(exc)
                        if code:
                            for name in matching:
                                if self._pools.get(name) is pool:
                                    self._remember_credential_refusal(name, credential_stamp, code)
                        raise
                    for name in matching:
                        if self._pools.get(name) is pool:
                            self._credential_refusals.pop(name, None)
                    if lease is not None:
                        conn.budget_release = lease.release
                        conn.budget_identify = lease.identify
                        conn.budget_ready = lease.ready
                        conn._open_migration_lock = lock_session
                    return conn

                @asynccontextmanager
                async def lock_session() -> AsyncIterator[SafeConnection]:
                    # Use the DDL session's connection settings even during a reload.
                    with budget.migration_slot(key):
                        auxiliary = SessionPool(
                            lambda: connect(auxiliary=True), self._session_init, max=1
                        )
                        try:
                            async with asyncio.timeout(timeout):
                                lock_conn = await auxiliary.acquire()
                            yield lock_conn
                        finally:
                            await protected(auxiliary.close())

                async def prepare(conn: SafeConnection) -> None:
                    for name, item in list(self._pools.items()):
                        if (
                            item is not pool
                            and not item.has_opened
                            and name in self._entries
                            and _database_key(self._loaded.get(name, self._entries[name])) == key
                        ):
                            self._pools.pop(name, None)
                            if item.vacant:
                                item.retire()
                                self._schedule_close(item)
                    conn.call_timeout = int(self.settings.query_timeout * 1000)
                    await self._session_init(conn)
                    if conn.budget_ready:
                        conn.budget_ready()

                pool = SessionPool(connect, prepare, max=self.settings.pool_max)
                pool.predecessors = tuple(barriers)
                pool.on_idle = budget.notify
                budget.register(pool)
                for name in matching:
                    self._pools[name] = pool
            return self._pools[slug]
        finally:
            self._lock.release()

    async def _retire(self, slug: str, pool: SessionPool) -> None:
        async with self._lock:
            if self._pools.get(slug) is pool:
                for name, current in self._pools.items():
                    if current is pool:
                        self.invalidate(name)
                self._start_retirement(pool)
        await pool.close()

    async def _return(
        self, slug: str, pool: SessionPool, conn: SafeConnection, discard: bool
    ) -> None:
        if conn.disposed:
            return
        if not discard and conn.is_healthy():
            # What the caller left open is rolled back; that must not take a query's time.
            conn.call_timeout = int(min(0.5, self.settings.query_timeout) * 1000)
        operation = asyncio.create_task(
            pool.drop(conn) if discard else pool.release(conn), name="glm-pool-return"
        )
        done, _ = await asyncio.wait([operation], timeout=min(2, self.settings.query_timeout + 1))
        if done and not operation.cancelled() and operation.exception() is None:
            return
        # A return that fails or does not come back: this pool is not lent from again. Its
        # close ends whatever is still in flight on its sessions, this one's included.
        if done and not operation.cancelled():
            logging.getLogger(__name__).error(
                "Returning a database session failed", exc_info=operation.exception()
            )
        await self._retire(slug, pool)
        operation.cancel()
        try:
            await operation
        except (Exception, asyncio.CancelledError):
            pass

    @asynccontextmanager
    async def connection(self, slug: str) -> AsyncIterator[Connection]:
        """Separate deadlines; cancelled or driver-error blocks discard their session."""
        pool: SessionPool | None = None
        conn: SafeConnection | None = None
        discard = False
        waiting_on_retirement = False
        try:
            async with asyncio.timeout(self.settings.connect_timeout):
                while True:
                    pool = await self.pool(slug)
                    self._raise_if_credential_refused(slug, self._credential_stamps.get(slug))
                    async with self._lock:
                        if self._pools.get(slug) is not pool:
                            waiting_on_retirement = True
                            continue
                        barriers = tuple(self._draining_slugs.get(slug, ()))
                    if barriers:
                        waiting_on_retirement = True
                        await asyncio.gather(*(asyncio.shield(task) for task in barriers))
                    waiting_on_retirement |= any(not task.done() for task in pool.predecessors)
                    try:
                        conn = await pool.acquire()
                    except PoolRetired:
                        waiting_on_retirement = True
                        async with self._lock:
                            if self._pools.get(slug) is pool:
                                self._start_retirement(pool)
                        continue
                    break
            lent, home = conn, pool
            conn.call_timeout = int(self.settings.query_timeout * 1000)
            conn.abort = lambda: self._return(slug, home, lent, True)
            try:
                from glm.archive.fence import pin

                conn._archive_barrier = lambda: self.connection(slug)
                key = (conn.dsn, conn.username)
                conn._archive_observe = lambda value: self._archive_epochs.__setitem__(key, value)
                pin(conn, slug, self._archive_epochs.get(key))
                yield conn
                if home.was_forced(lent):
                    raise oracledb.InterfaceError(
                        "Notebook database is temporarily unavailable / 筆記本資料庫暫時無法使用"
                    )
            except (oracledb.Error, TimeoutError, asyncio.CancelledError, GeneratorExit):
                discard = True
                raise
            finally:
                events.released(conn)
                await protected(self._return(slug, pool, conn, discard or conn.tainted))
        except (oracledb.Error, TimeoutError, asyncio.CancelledError) as exc:
            if not isinstance(exc, asyncio.CancelledError):
                self._discard_readiness(slug)
            if conn is None and pool is not None and pool.vacant:
                # A pool that could not open its first session is not kept. (A caller that
                # only stopped waiting takes nothing from the callers still waiting: their
                # pool is not vacant.)
                async with self._lock:
                    if self._pools.get(slug) is pool and pool.vacant:
                        pool.retire()
                        for name in [name for name, item in self._pools.items() if item is pool]:
                            self._pools.pop(name)
                        self._schedule_close(pool)
            elif conn is None and pool is not None and pool.opened == 0:
                self._schedule_prune(pool)
            if (
                isinstance(exc, TimeoutError)
                and conn is None
                and pool is not None
                and (waiting_on_retirement or any(not task.done() for task in pool.predecessors))
            ):
                raise oracledb.InterfaceError(
                    "Notebook database is temporarily unavailable / 筆記本資料庫暫時無法使用"
                ) from exc
            raise

    async def probe(
        self, slug: str, *, force: bool = False, include_counts: bool = False
    ) -> DatabaseInfo:
        """Cache readiness briefly; counts are opt-in for listings, never the request hot path."""
        await self.pool(slug)
        async with self._probe_locks[slug]:
            cached = self._readiness.get(slug)
            if not force and cached and cached[0] > self.clock():
                info = cached[1].model_copy(deep=True)
            else:
                generation = self._generation[slug]
                info = await self._inspect(slug)
                if generation == self._generation[slug]:
                    ttl = self.settings.readiness_ttl
                    if info.state != "ready":
                        ttl = min(ttl, 2)
                    self._readiness[slug] = (self.clock() + ttl, info)
        if include_counts and info.state == "ready":
            try:
                async with self.connection(slug) as conn:
                    async with asyncio.timeout(self.settings.query_timeout):
                        if not await archive_fence.readable(conn):
                            self._discard_readiness(slug)
                            self._log_probe_recovery(slug)
                            return DatabaseInfo(
                                slug=slug, state="needs_migration", notebook_id=info.notebook_id
                            )
                        data = await one(
                            conn,
                            """select title,icon,
                            (select count(*) from sources where deleted_at is null) as sources,
                            (select count(*) from chunks where is_current=1) as chunks
                            from notebook""",
                        )
                if data:
                    info = info.model_copy(
                        update={
                            "title": data["title"],
                            "icon": data["icon"],
                            "counts": {"sources": data["sources"], "chunks": data["chunks"]},
                        }
                    )
            except MissingNotebookConfiguration:
                raise
            except Exception as exc:
                self._discard_readiness(slug)
                self._log_probe_failure(slug, exc)
                return DatabaseInfo(
                    slug=slug, state="unreachable", error=public_database_error(exc)
                )
        if info.state != "unreachable":
            self._log_probe_recovery(slug)
        return info

    async def _inspect(self, slug: str) -> DatabaseInfo:
        try:
            async with self.connection(slug) as conn:
                async with asyncio.timeout(
                    self.settings.probe_timeout or self.settings.query_timeout
                ):
                    if not await archive_fence.readable(conn):
                        return DatabaseInfo(
                            slug=slug,
                            state="needs_migration",
                            notebook_id=await _notebook_identity(conn),
                        )
                    try:
                        applied = await rows(
                            conn, "select version,name,checksum from schema_migrations"
                        )
                    except Exception as exc:
                        if error_code(exc) == 942:
                            return DatabaseInfo(slug=slug, state="uninitialized")
                        raise
                    current = {r["version"]: r for r in applied}
                    version = max(current, default=0)
                    pending = any(
                        m.version not in current
                        or current[m.version]["checksum"] != m.checksum
                        or current[m.version]["name"] != m.name
                        for m in discover()
                    )
                    if pending:
                        return DatabaseInfo(
                            slug=slug,
                            state="needs_migration",
                            schema_version=version,
                            notebook_id=await _notebook_identity(conn),
                        )
                    if 91 in current:
                        notebook = await one(
                            conn,
                            """select id,title,icon,
                            (select count(*) from archive_restore) as restoring,
                            (select generation from archive_fence where singleton=1) as generation
                            from notebook""",
                        )
                        if notebook:
                            self._archive_epochs[(conn.dsn, conn.username)] = notebook["generation"]
                    elif 90 in current:
                        notebook = await one(
                            conn,
                            """select id,title,icon,
                            (select count(*) from archive_restore) as restoring
                            from notebook""",
                        )
                    else:
                        notebook = await one(
                            conn, "select id,title,icon,0 as restoring from notebook"
                        )
                    if notebook is None:
                        return DatabaseInfo(
                            slug=slug, state="uninitialized", schema_version=version
                        )
                    if notebook.get("restoring"):
                        return DatabaseInfo(
                            slug=slug,
                            state="needs_migration",
                            schema_version=version,
                            notebook_id=str(notebook["id"]),
                        )
                    identify = cast(SafeConnection, conn).budget_identify
                    if identify:
                        identify(str(notebook["id"]))
                    return DatabaseInfo(
                        slug=slug,
                        state="ready",
                        schema_version=version,
                        title=notebook["title"],
                        icon=notebook["icon"],
                        notebook_id=notebook["id"],
                    )
        except MissingNotebookConfiguration:
            raise
        except Exception as exc:
            self._log_probe_failure(slug, exc)
            return DatabaseInfo(slug=slug, state="unreachable", error=public_database_error(exc))

    async def _cloud_hint(self, slug: str, config: DatabaseConfig) -> tuple[str, str]:
        from glm.cloud.monitor import hint

        cached = self._cloud_readiness.get(slug)
        if cached and cached[0] > self.clock():
            return cached[1]
        generation = self._generation[slug]
        result = await hint(slug, config)
        if generation == self._generation[slug]:
            self._cloud_readiness[slug] = (self.clock() + self.settings.readiness_ttl, result)
        return result

    async def _list_entry(self, slug: str, config: DatabaseConfig) -> DatabaseInfo:
        if config.cloud is None:
            return await self.probe(slug, include_counts=True)
        if slug in await self.entries():
            await self.pool(slug)
        else:
            config.connect_args()
        # Coalesce concurrent HTTP lists, and cache both real hints and successful SQL readiness.
        async with self._listing_locks[slug]:
            generation = self._generation[slug]
            cloud_task = asyncio.create_task(self._cloud_hint(slug, config))
            probe_task = asyncio.create_task(self.probe(slug, include_counts=True))
            try:
                done, _ = await asyncio.wait(
                    (probe_task, cloud_task), return_when=asyncio.FIRST_COMPLETED
                )
                if probe_task in done:
                    info = probe_task.result()
                    if info.state != "unreachable":
                        if generation == self._generation[slug]:
                            self._cloud_readiness[slug] = (
                                self.clock() + self.settings.readiness_ttl,
                                ("AVAILABLE", ""),
                            )
                        return info
                    # The hint already has its own deadline, measured from the race's start.
                    hint_val = await cloud_task
                    state, notice = hint_val
                    info.cloud_state, info.cloud_notice = state, notice
                    if state not in {"AVAILABLE", "UNKNOWN"}:
                        info.error = notice or f"Cloud database is {state}"
                    info.cloud_stop_reason = getattr(hint_val, "stop_reason", None) or (
                        ("manual" if config.cloud.autostart is False else "idle")
                        if state == "STOPPED"
                        else None
                    )
                    info.cloud_stops_at = getattr(hint_val, "stops_at", None)
                    info.cloud_deletes_at = getattr(hint_val, "deletes_at", None)
                    return info
                hint_val = cloud_task.result()
                state, notice = hint_val
                stop_reason = getattr(hint_val, "stop_reason", None) or (
                    ("manual" if config.cloud.autostart is False else "idle")
                    if state == "STOPPED"
                    else None
                )
                if state not in {"AVAILABLE", "UNKNOWN"}:
                    # Cancel the cold acquire too: never strand a pool creator in a TLS handshake.
                    return DatabaseInfo(
                        slug=slug,
                        state="unreachable",
                        error=(notice or f"Cloud database is {state}"),
                        cloud_state=state,
                        cloud_notice=notice,
                        cloud_stop_reason=stop_reason,
                        cloud_stops_at=getattr(hint_val, "stops_at", None),
                        cloud_deletes_at=getattr(hint_val, "deletes_at", None),
                    )
                info = await probe_task
                if info.state == "unreachable":
                    info.cloud_state, info.cloud_notice = state, notice
                    info.cloud_stop_reason = stop_reason
                    info.cloud_stops_at = getattr(hint_val, "stops_at", None)
                    info.cloud_deletes_at = getattr(hint_val, "deletes_at", None)
                return info
            finally:
                for task in (probe_task, cloud_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(probe_task, cloud_task, return_exceptions=True)

    async def _list_one(self, slug: str, config: DatabaseConfig) -> DatabaseInfo | None:
        try:
            return await self._list_entry(slug, config)
        except asyncio.CancelledError:
            raise
        except MissingNotebookConfiguration:
            info = DatabaseInfo(
                slug=slug, state="unreachable", error="notebook_configuration_unavailable"
            )
            if config.cloud is not None:
                try:
                    async with asyncio.timeout(max(0.0, LIST_DEADLINE_SECONDS / 2)):
                        async with self._listing_locks[slug]:
                            hint_val = await self._cloud_hint(slug, config)
                    state, notice = hint_val
                    info.cloud_state, info.cloud_notice = state, notice
                    info.cloud_stop_reason = getattr(hint_val, "stop_reason", None) or (
                        ("manual" if config.cloud.autostart is False else "idle")
                        if state == "STOPPED"
                        else None
                    )
                    info.cloud_stops_at = getattr(hint_val, "stops_at", None)
                    info.cloud_deletes_at = getattr(hint_val, "deletes_at", None)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "Cloud status hint unavailable: %s (%s)", slug, type(exc).__name__
                    )
            return info
        except KeyError as exc:
            try:
                current_entries = await self.entries()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            else:
                if slug not in current_entries:
                    return None
            logging.getLogger(__name__).warning("Notebook listing failed: %s", slug, exc_info=exc)
            return DatabaseInfo(slug=slug, state="unreachable", error=public_database_error(exc))
        except Exception as exc:
            logging.getLogger(__name__).warning("Notebook listing failed: %s", slug, exc_info=exc)
            return DatabaseInfo(slug=slug, state="unreachable", error=public_database_error(exc))

    async def list(self) -> list[DatabaseInfo]:
        deadline = request_deadline()
        entries = await entries_within(self, deadline)
        tasks = {
            slug: asyncio.create_task(self._list_one(slug, config), name=f"glm-list-{slug}")
            for slug, config in entries.items()
        }
        still = await finish_within(tasks, deadline=deadline)
        results: list[DatabaseInfo] = []
        for slug, task in tasks.items():
            if _unfinished(task, still):
                results.append(DatabaseInfo(slug=slug, state="unreachable", error="timeout"))
                continue
            exc = task.exception()
            if exc is not None:
                logging.getLogger(__name__).warning(
                    "Notebook listing failed: %s", slug, exc_info=exc
                )
                results.append(
                    DatabaseInfo(slug=slug, state="unreachable", error=public_database_error(exc))
                )
                continue
            info = task.result()
            if info is not None:
                results.append(info)
        marked = self._mark_duplicates(entries, results)
        for item in marked:
            if entries[item.slug].federation == "on_request":
                item.federation = "on_request"
        return marked

    def _mark_duplicates(
        self, entries: dict[str, DatabaseConfig], results: list[DatabaseInfo]
    ) -> list[DatabaseInfo]:
        results = [info.model_copy(update={"duplicate_of": None}, deep=True) for info in results]
        seen: dict[str, str] = {}
        for info in results:
            if info.notebook_id is None or info.slug not in entries:
                continue
            first = seen.setdefault(info.notebook_id, info.slug)
            if first != info.slug and self._connection_signature(
                entries[first]
            ) != self._connection_signature(entries[info.slug]):
                info.duplicate_of = first
        return results

    async def duplicates(self) -> list[DatabaseInfo]:
        """Inspect notebook identities without fetching cloud hints or listing counts."""
        deadline = request_deadline()
        entries = await entries_within(self, deadline)
        tasks = {
            slug: asyncio.create_task(self.probe(slug), name=f"glm-duplicate-{slug}")
            for slug in entries
        }
        still = await finish_within(tasks, deadline=deadline)
        results: list[DatabaseInfo] = []
        for slug, task in tasks.items():
            if _unfinished(task, still):
                results.append(DatabaseInfo(slug=slug, state="unreachable", error="timeout"))
                continue
            exc = task.exception()
            if isinstance(exc, MissingNotebookConfiguration):
                results.append(
                    DatabaseInfo(
                        slug=slug,
                        state="unreachable",
                        error="notebook_configuration_unavailable",
                    )
                )
                continue
            if exc is not None:
                continue
            info = task.result()
            if isinstance(info, DatabaseInfo):
                results.append(info)
        return self._mark_duplicates(entries, results)

    def _schedule_close(self, pool: SessionPool) -> None:
        task = asyncio.create_task(pool.close(), name="glm-pool-close")
        self._closing.add(task)
        task.add_done_callback(self._close_ended)

    def _schedule_prune(self, pool: SessionPool) -> None:
        if pool in self._pruning:
            return
        self._pruning.add(pool)

        async def prune() -> None:
            await pool.wait_empty()
            async with self._lock:
                names = [name for name, item in self._pools.items() if item is pool]
                if names and pool.vacant:
                    pool.retire()
                    for name in names:
                        self._pools.pop(name)
                    self._schedule_close(pool)

        task = asyncio.create_task(prune(), name="glm-pool-prune")
        self._closing.add(task)

        def ended(done: asyncio.Task[None]) -> None:
            self._pruning.discard(pool)
            self._close_ended(done)

        task.add_done_callback(ended)

    def _close_ended(self, task: asyncio.Task[None]) -> None:
        self._closing.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logging.getLogger(__name__).error(
                "Closing a session pool failed", exc_info=task.exception()
            )

    def track_background(self, task: asyncio.Task[Any]) -> None:
        """Own work that can outlive its HTTP request but uses this registry."""
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _finish_background(self) -> None:
        deadline = self.clock() + self.settings.shutdown_grace_seconds
        while tasks := self._background.copy():
            _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - self.clock()))
            await cancel_tasks(pending)
            self._background.difference_update(tasks)

    async def close(self) -> None:
        # Also covers ASGI clients that never enter the application lifespan.
        if self._background:
            await protected(self._finish_background())
        async with self._lock:
            pools = set(self._pools.values()) | set(self._retired)
            for pool in list(self._pools.values()):
                self._start_retirement(pool, replacing=False)
            self._readiness.clear()
            self._cloud_readiness.clear()
            self._credential_refusals.clear()
            self._credential_stamps.clear()
            self._probe_failures.clear()
        for pool in pools:
            self._schedule_close(pool)
        while self._closing:
            await asyncio.wait(list(self._closing))
