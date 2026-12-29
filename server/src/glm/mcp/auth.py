"""Bearer-only access shared by the external protocols; no cookie authentication.

Global endpoints check every notebook in parallel, each within its own short limit, so
one database that does not answer never holds up the others. A notebook the caller may
see but that is not ready is reported with the reason and what to do about it.
"""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import Request

from glm.api.errors import APIError, DatabaseSessionLimit
from glm.asyncio_tools import cancel_tasks
from glm.auth.grants import db_identity, extract_bearer
from glm.db.registry import DatabaseConfig, DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import public_database_error, session_limit
from glm.dto import AccessToken, DatabaseInfo
from glm.mcp.settings import MCPSettings
from glm.store import tokens


class InsufficientScope(APIError):
    """A notebook token verified, but no grant permits this operation."""

    def __init__(self, scope: str) -> None:
        super().__init__(403, "insufficient_scope", f"Token requires the {scope} scope")


@dataclass(frozen=True)
class Access:
    actor: str
    name: str
    scopes: frozenset[str]
    token: AccessToken | None = None

    def require(self, scope: str) -> None:
        if "ingest" in self.scopes or scope not in self.scopes:
            raise InsufficientScope(scope)


LOCAL = Access("user:local", "local", frozenset({"read", "write"}))
REQUEST_DEADLINE_SECONDS = 30.0


@dataclass(frozen=True)
class Unavailable:
    """Why a notebook cannot serve requests now, in a sentence a person can act on."""

    slug: str
    state: str  # needs_migration | uninitialized | unreachable | stopped
    reason: str
    retry_after: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"slug": self.slug, "state": self.state, "reason": self.reason}


class NotebookUnavailable(APIError):
    def __init__(self, notice: Unavailable) -> None:
        super().__init__(503, f"notebook_{notice.state}", notice.reason)
        self.notice = notice

    @property
    def headers(self) -> dict[str, str]:
        retry = self.notice.retry_after
        return {"Retry-After": str(retry)} if retry else {}


@dataclass
class Survey:
    access: dict[str, Access] = field(default_factory=dict)
    unavailable: dict[str, Unavailable] = field(default_factory=dict)
    verified: dict[str, Access] = field(default_factory=dict)
    # Notebooks that could not be checked for this (non-owner) credential.
    unchecked: int = 0

    def note(self) -> str | None:
        if not self.unchecked:
            return None
        return (
            f"{self.unchecked} other notebook(s) did not answer, so this token could not be "
            "checked against them; try again later."
        )


def explain(slug: str, info: DatabaseInfo, config: DatabaseConfig | None) -> Unavailable:
    if info.error == "notebook_configuration_unavailable":
        return Unavailable(
            slug,
            "configuration_unavailable",
            "Notebook configuration is unavailable / 筆記本設定無法使用",
        )
    if info.state == "needs_migration":
        return Unavailable(
            slug,
            "needs_migration",
            f"Notebook `{slug}` needs a database migration: run `glm db migrate {slug}`.",
        )
    if info.state == "uninitialized":
        return Unavailable(
            slug,
            "uninitialized",
            f'Notebook `{slug}` is not initialised: run `glm db init {slug} --title "<title>"`.',
        )
    if info.cloud_state in {"STOPPED", "STOPPING"}:
        notice = f" {info.cloud_notice}" if info.cloud_notice else ""
        return Unavailable(
            slug,
            "stopped",
            f"Notebook `{slug}` is a cloud database that is stopped: start it with "
            f"`glm cloud start {slug}` (see docs/CLOUD.md).{notice}",
        )
    if info.cloud_state == "STARTING":
        return Unavailable(
            slug,
            "unreachable",
            f"Notebook `{slug}` is a cloud database that is starting; retry in a minute.",
            60,
        )
    where = " cloud" if config and config.cloud else ""
    return Unavailable(
        slug,
        "unreachable",
        f"Notebook `{slug}`'s{where} database is not reachable right now; retry later, and "
        f"check it with `glm db check {slug}` if this persists.",
        30,
    )


# Registry ownership prevents stale object IDs and releases memory on shutdown/collection.
_silent: WeakKeyDictionary[
    DatabaseRegistry, dict[str, tuple[float, DatabaseConfig | None, DatabaseInfo]]
] = WeakKeyDictionary()


def _missing_scope(
    scopes: Collection[str], any_scopes: tuple[str, ...], required: tuple[str, ...]
) -> str | None:
    for scope in required:
        if scope not in scopes:
            return scope
    if any_scopes and not any(scope in scopes for scope in any_scopes):
        return " or ".join(any_scopes)
    return None


async def check(
    reg: DatabaseRegistry,
    slug: str,
    config: DatabaseConfig | None,
    seconds: float,
    secret: str | None,
    any_scopes: tuple[str, ...] = (),
    required: tuple[str, ...] = (),
) -> tuple[DatabaseInfo | None, AccessToken | None]:
    """Check a notebook; return a token without readiness if it lacks the required scopes."""
    token = None
    authorized = secret is None
    try:
        async with asyncio.timeout(seconds):
            await reg.pool(slug)
            # Verification and scope must precede even a cached readiness result.
            if secret is not None:
                async with reg.connection(slug) as conn:
                    token = await tokens.verify(conn, secret, record_use=False)
                if token is None or "ingest" in token.scopes:
                    return None, None
                if _missing_scope(token.scopes, any_scopes, required):
                    return None, token
                authorized = True
            memory = _silent.get(reg, {})
            for name, (until, _, _) in list(memory.items()):
                if until <= time.monotonic():
                    del memory[name]
            cached = memory.get(slug)
            if cached and cached[1] != config:
                memory.pop(slug, None)
            elif cached is not None:
                return cached[2].model_copy(deep=True), token
            # The registry already owns the readiness/cloud-hint race and joins its
            # losing task. A stopped database's silent socket must not hide its hint.
            info = (
                await reg._list_entry(slug, config)
                if config and config.cloud
                else await reg.probe(slug)
            )
            if secret is not None and info.state != "ready":
                logging.getLogger(__name__).warning(
                    "Protocol authentication unavailable: %s state=%s", slug, info.state
                )
            return info, token
    except asyncio.CancelledError:
        raise
    except MissingNotebookConfiguration:
        return DatabaseInfo(
            slug=slug, state="unreachable", error="notebook_configuration_unavailable"
        ), token
    except Exception as exc:
        error = (
            public_database_error(exc)
            if session_limit(exc)
            else f"no answer within {seconds:g} s"
            if isinstance(exc, TimeoutError)
            else type(exc).__name__
        )
        logging.getLogger(__name__).warning(
            "Protocol token check unavailable: %s (%s)", slug, error
        )
        info = DatabaseInfo(slug=slug, state="unreachable", error=error)
        if isinstance(exc, TimeoutError) and authorized:
            settings = MCPSettings()
            _silent.setdefault(reg, {})[slug] = (
                time.monotonic() + settings.mcp_unreachable_seconds,
                config.model_copy(deep=True) if config else None,
                info,
            )
        return info, token


async def survey(
    request: Request,
    slug: str | None = None,
    *,
    deadline: float | None = None,
    scopes: Iterable[str] = (),
    allow_auth_disabled: bool = True,
    any_scopes: tuple[str, ...] = (),
) -> Survey:
    """Credentials first, then the notebooks: bounded parallel fan-out, or the one named.

    The owner is told everything. A notebook token learns the state of a notebook only
    where it verifies with the required scope. Global callers with a qualifying
    grant may see an anonymous count of other notebooks that could not be checked.
    """
    reg: DatabaseRegistry = request.app.state.registry
    privileged, secret = extract_bearer(request, allow_auth_disabled=allow_auth_disabled)
    entries = await reg.entries()
    if slug and slug not in entries:
        if privileged:
            raise APIError(404, "notebook_not_found", "Unknown notebook")
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    required = tuple(scopes)
    slugs = [slug] if slug else sorted(entries)
    seconds = MCPSettings().mcp_probe_seconds
    effective_deadline = deadline or getattr(request.state, "request_deadline", None)
    if effective_deadline is None and slug is None:
        effective_deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    semaphore = asyncio.Semaphore(4)
    db_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    async def inspect(nb: str) -> tuple[DatabaseInfo | None, AccessToken | None]:
        try:
            cfg = entries.get(nb)
            key = db_identity(nb, cfg)
            async with db_locks[key], semaphore:
                budget = seconds
                if effective_deadline is not None:
                    budget = min(budget, max(0.0, effective_deadline - time.monotonic()))
                    if budget <= 0:
                        return (
                            DatabaseInfo(
                                slug=nb,
                                state="unreachable",
                                error=f"no answer within {seconds:g} s",
                            ),
                            None,
                        )
                credential = None if privileged else secret
                return await check(reg, nb, cfg, budget, credential, any_scopes, required)
        except asyncio.CancelledError:
            raise
        except MissingNotebookConfiguration:
            return DatabaseInfo(
                slug=nb, state="unreachable", error="notebook_configuration_unavailable"
            ), None
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Protocol token check unavailable: %s (%s)", nb, type(exc).__name__
            )
            return DatabaseInfo(slug=nb, state="unreachable", error=type(exc).__name__), None

    tasks = [asyncio.create_task(inspect(nb)) for nb in slugs]
    try:
        if not tasks:
            done: set[asyncio.Task[tuple[DatabaseInfo | None, AccessToken | None]]] = set()
        elif effective_deadline is not None:
            remaining = max(0.0, effective_deadline - time.monotonic())
            done, _ = await asyncio.wait(tasks, timeout=remaining)
        else:
            await asyncio.gather(*tasks, return_exceptions=True)
            done = set(tasks)
    finally:
        still_running = await cancel_tasks(tasks, slugs=slugs)

    results: list[tuple[DatabaseInfo | None, AccessToken | None]] = []
    for nb, task in zip(slugs, tasks, strict=True):
        if task in still_running or task not in done or not task.done() or task.cancelled():
            results.append(
                (
                    DatabaseInfo(
                        slug=nb,
                        state="unreachable",
                        error=f"no answer within {seconds:g} s",
                    ),
                    None,
                )
            )
            continue
        exc = task.exception()
        if exc is not None:
            logging.getLogger(__name__).warning(
                "Protocol token check unavailable: %s (%s)", nb, type(exc).__name__
            )
            results.append(
                (DatabaseInfo(slug=nb, state="unreachable", error=type(exc).__name__), None)
            )
        else:
            results.append(task.result())

    found = Survey()
    capacity = False
    denied_scope = None
    for nb, (info, token) in zip(slugs, results, strict=True):
        if privileged:
            acc = Access("user:owner", "owner", LOCAL.scopes)
        elif token is not None:
            acc = Access(f"token:{token.id}", token.name, frozenset(token.scopes), token)
        else:
            # Never use an unchecked notebook's diagnosis for a global fallback.
            if not slug and info is not None and info.state == "unreachable":
                found.unchecked += 1
            continue
        if missing := _missing_scope(acc.scopes, any_scopes, required):
            # Another notebook may grant this same credential the requested access.
            denied_scope = missing
            continue
        if info is None:
            continue
        found.verified[nb] = acc
        if info.state == "ready":
            found.access[nb] = acc
            continue
        if info.state == "unreachable" and session_limit(info.error):
            capacity = True
        notice = explain(nb, info, entries.get(nb))
        if privileged and notice.state == "unreachable" and info.error:
            notice = Unavailable(
                nb, notice.state, f"{notice.reason} ({info.error})", notice.retry_after
            )
        found.unavailable[nb] = notice

    if capacity and not found.access:
        raise DatabaseSessionLimit()
    if slug and slug in found.unavailable:
        raise NotebookUnavailable(found.unavailable[slug])
    if denied_scope and not found.verified:
        raise InsufficientScope(denied_scope)
    if not privileged and not found.verified:
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    return found


async def accessible(request: Request, slug: str | None = None) -> dict[str, Access]:
    return (await survey(request, slug)).access
