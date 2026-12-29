"""Shared bearer verification and bounded multi-notebook grant survey."""

import asyncio
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import Request

from glm.api.auth_delay import mark_attempt
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.asyncio_tools import cancel_tasks
from glm.auth.owner import matches_owner_header
from glm.db.registry import DatabaseConfig, DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import session_limit
from glm.dto import AccessToken
from glm.store import tokens

logger = logging.getLogger(__name__)
STANDARD_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{64}")
OWNER_SCOPES = tuple(sorted(tokens.ALLOWED_SCOPES - {"ingest"}))
REQUEST_DEADLINE_SECONDS = 30.0


@dataclass(frozen=True)
class VerifiedGrant:
    slug: str
    actor: str
    name: str
    scopes: tuple[str, ...]
    expires_at: datetime | None = None
    token: AccessToken | None = None


@dataclass
class GrantSurvey:
    privileged: bool
    grants: dict[str, VerifiedGrant] = field(default_factory=dict)
    unchecked: int = 0
    configuration_unavailable: bool = False
    session_limit: bool = False


def db_identity(slug: str, config: DatabaseConfig | None) -> tuple[str, str]:
    if config is None:
        return (slug, "")
    return (config.dsn, config.user.upper())


def extract_bearer(
    request: Request, *, allow_auth_disabled: bool = True
) -> tuple[bool, str | None]:
    """Validate bearer header shape without opening any database session."""
    reg: DatabaseRegistry = request.app.state.registry
    header = request.headers.get("authorization", "")
    if matches_owner_header(reg.settings.owner_token, header.encode("latin1")):
        mark_attempt(request)
        return True, None
    scheme, _, secret = header.partition(" ")
    secret = secret.strip()
    if scheme.lower() == "bearer" and secret:
        mark_attempt(request)
    if secret.startswith(tokens.INGEST_PREFIX):
        raise APIError(403, "insufficient_scope", "Publisher credentials require the publish API")
    if allow_auth_disabled and reg.settings.auth_disabled:
        return True, None
    if scheme.lower() != "bearer" or not secret:
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    if STANDARD_TOKEN_PATTERN.fullmatch(secret) is None:
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    return False, secret


async def verify_one(
    reg: DatabaseRegistry,
    slug: str,
    secret: str,
    *,
    timeout_seconds: float = 3.0,
) -> tuple[AccessToken | None, bool]:
    """Verify a standard bearer secret against one notebook within `timeout_seconds`.

    Returns `(token, unchecked)` where `unchecked` is True only when the database
    could not be queried (timeout, connection error, etc.). Missing notebook
    configuration is raised so the caller can retain that reason.
    """
    try:
        async with asyncio.timeout(timeout_seconds):
            async with reg.connection(slug) as conn:
                token = await tokens.verify(conn, secret, record_use=False)
            if token is None or "ingest" in token.scopes:
                return None, False
            return token, False
    except asyncio.CancelledError:
        raise
    except MissingNotebookConfiguration:
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from exc
        logger.warning("Notebook token verification unavailable: %s (%s)", slug, type(exc).__name__)
        return None, True


async def verify_secret_across(
    reg: DatabaseRegistry,
    secret: str | None,
    *,
    privileged: bool = False,
    slugs: list[str] | None = None,
    timeout_seconds: float = 3.0,
    concurrency: int = 4,
    deadline: float | None = None,
    require_ready: bool = False,
) -> GrantSurvey:
    """Verify a secret across configured notebooks in parallel (at most `concurrency` at once)."""
    entries = await reg.entries()
    targets = sorted(entries) if slugs is None else [s for s in slugs if s in entries]
    if privileged:
        return GrantSurvey(
            privileged=True,
            grants={
                slug: VerifiedGrant(
                    slug=slug,
                    actor="user:owner",
                    name="owner",
                    scopes=OWNER_SCOPES,
                )
                for slug in targets
            },
            unchecked=0,
        )
    if secret is None or STANDARD_TOKEN_PATTERN.fullmatch(secret) is None:
        return GrantSurvey(privileged=False)

    effective_deadline = (
        deadline if deadline is not None else (time.monotonic() + REQUEST_DEADLINE_SECONDS)
    )
    semaphore = asyncio.Semaphore(concurrency)
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    configuration_failures: set[str] = set()
    capacity_failures: set[str] = set()
    unchecked_aliases: set[str] = set()
    for slug in targets:
        groups[db_identity(slug, entries.get(slug))].append(slug)

    async def inspect(slugs: list[str]) -> tuple[AccessToken | None, bool]:
        try:
            async with semaphore:
                not_ready = False
                for slug in slugs:
                    budget = min(timeout_seconds, max(0.0, effective_deadline - time.monotonic()))
                    if budget <= 0:
                        return None, True
                    try:
                        token, failed = await verify_one(reg, slug, secret, timeout_seconds=budget)
                        if failed:
                            continue
                        if token is None:
                            return None, False
                        if require_ready:
                            probe_budget = min(
                                timeout_seconds, max(0.0, effective_deadline - time.monotonic())
                            )
                            if probe_budget <= 0:
                                return None, True
                            async with asyncio.timeout(probe_budget):
                                info = await reg.probe(slug)
                            if info.state != "ready":
                                if session_limit(info.error):
                                    capacity_failures.add(slug)
                                logger.warning(
                                    "Browser authentication unavailable: %s state=%s",
                                    slug,
                                    info.state,
                                )
                                not_ready = True
                                continue
                        for alias in slugs:
                            if alias == slug or alias in configuration_failures:
                                continue
                            remaining = max(0.0, effective_deadline - time.monotonic())
                            if remaining <= 0:
                                unchecked_aliases.add(alias)
                                continue
                            try:
                                async with asyncio.timeout(min(timeout_seconds, remaining)):
                                    await reg.pool(alias)
                            except MissingNotebookConfiguration:
                                configuration_failures.add(alias)
                            except (TimeoutError, KeyError):
                                unchecked_aliases.add(alias)
                        return token, False
                    except asyncio.CancelledError:
                        raise
                    except MissingNotebookConfiguration:
                        configuration_failures.add(slug)
                    except DatabaseSessionLimit:
                        capacity_failures.add(slug)
                    except Exception as exc:
                        logger.warning(
                            "Notebook token verification unavailable: %s (%s)",
                            slug,
                            type(exc).__name__,
                        )
                return None, not not_ready
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Notebook token verification unavailable: %s (%s)", slugs[0], type(exc).__name__
            )
            return None, True

    batches = list(groups.values())
    tasks = [asyncio.create_task(inspect(batch)) for batch in batches]
    try:
        remaining = max(0.0, effective_deadline - time.monotonic())
        done, _ = await asyncio.wait(tasks, timeout=remaining) if tasks else (set(), set())
    finally:
        still_running = await cancel_tasks(tasks, slugs=[batch[0] for batch in batches])

    survey = GrantSurvey(privileged=False)
    for batch, task in zip(batches, tasks, strict=True):
        if (
            task in done
            and task not in still_running
            and task.done()
            and not task.cancelled()
            and task.exception() is None
        ):
            token, failed = task.result()
            if token is not None:
                for slug in batch:
                    if slug in configuration_failures or slug in unchecked_aliases:
                        survey.unchecked += 1
                        continue
                    survey.grants[slug] = VerifiedGrant(
                        slug=slug,
                        actor=f"token:{token.id}",
                        name=token.name,
                        scopes=tuple(token.scopes),
                        expires_at=token.expires_at,
                        token=token,
                    )
            elif failed:
                survey.unchecked += len(batch)
        else:
            if task not in still_running and task in done and task.done() and not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(
                        "Notebook token verification unavailable: %s (%s)",
                        batch[0],
                        type(exc).__name__,
                    )
            survey.unchecked += len(batch)
    survey.grants = {slug: survey.grants[slug] for slug in targets if slug in survey.grants}
    survey.configuration_unavailable = bool(configuration_failures)
    survey.session_limit = bool(capacity_failures)
    return survey


async def verify_bearer(
    request: Request,
    *,
    slugs: list[str] | None = None,
    timeout_seconds: float = 3.0,
    deadline: float | None = None,
) -> GrantSurvey:
    """Authenticate a standard or owner bearer header and return its verified grants."""
    privileged, secret = extract_bearer(request)
    effective_deadline = (
        deadline if deadline is not None else (time.monotonic() + REQUEST_DEADLINE_SECONDS)
    )
    survey = await verify_secret_across(
        request.app.state.registry,
        secret,
        privileged=privileged,
        slugs=slugs,
        timeout_seconds=timeout_seconds,
        deadline=effective_deadline,
    )
    if not survey.privileged and not survey.grants:
        if survey.configuration_unavailable:
            raise MissingNotebookConfiguration("notebook")
        if survey.session_limit:
            raise DatabaseSessionLimit()
        raise APIError(401, "unauthorized", "Invalid or expired notebook token")
    return survey
