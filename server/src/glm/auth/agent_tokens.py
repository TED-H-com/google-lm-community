"""Owner orchestration for shared agent credentials across independent notebook databases."""

import asyncio
import logging
import time
from collections import defaultdict
from typing import Literal

from pydantic import Field, PrivateAttr, ValidationError, model_validator

from glm.api.errors import APIError, DatabaseSessionLimit
from glm.asyncio_tools import cancel_tasks
from glm.auth.grants import db_identity
from glm.db.registry import DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import session_limit, transaction
from glm.dto import (
    DTO,
    AccessToken,
    CredentialKind,
    Problem,
    RequestBody,
    TokenCreate,
    UTCDateTime,
)
from glm.store import audit, tokens

logger = logging.getLogger(__name__)
OWNER_OPERATION_TIMEOUT = 5.0
OWNER_REQUEST_TIMEOUT = 30.0
OWNER_CONCURRENCY = 4


class AgentGrantSpec(RequestBody):
    notebook: str = Field(min_length=1, max_length=200)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    scopes: list[str] = Field(min_length=1)
    expires_at: UTCDateTime | None = None
    producer: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")


class AgentTokenCreate(RequestBody):
    name: str = Field(min_length=1, max_length=200)
    kind: CredentialKind = "standard"
    grants: list[AgentGrantSpec] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_manifest(self) -> "AgentTokenCreate":
        if not self.name.strip():
            raise ValueError("name must not be blank")
        seen: set[str] = set()
        for grant in self.grants:
            if not grant.notebook.strip():
                raise ValueError("notebook must not be blank")
            if grant.notebook in seen:
                raise ValueError(f"Duplicate notebook in grants: {grant.notebook}")
            seen.add(grant.notebook)
            local_name = grant.name if grant.name is not None else self.name
            if not local_name.strip():
                raise ValueError("grant name must not be blank")
            spec = TokenCreate(
                name=local_name,
                scopes=grant.scopes,
                expires_at=grant.expires_at,
                producer=grant.producer,
            )
            tokens.validate_grant_spec(spec, kind=self.kind)
        return self


class AgentGrantCopy(RequestBody):
    copy_from: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    scopes: list[str] = Field(min_length=1)
    expires_at: UTCDateTime | None = None
    producer: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")

    @model_validator(mode="after")
    def validate_spec(self) -> "AgentGrantCopy":
        if not self.copy_from.strip() or not self.name.strip():
            raise ValueError("copy_from and name must not be blank")
        spec = TokenCreate(
            name=self.name,
            scopes=self.scopes,
            expires_at=self.expires_at,
            producer=self.producer,
        )
        tokens.validate_grant_spec(spec)
        return self


GrantStatus = Literal["created", "unchanged", "revoked", "absent", "failed", "unknown"]


class GrantOutcome(DTO):
    notebook: str
    status: GrantStatus
    record: AccessToken | None = None
    error: Problem | None = None


class AgentTokenCreated(DTO):
    _session_limit: bool = PrivateAttr(default=False)
    id: str
    token: str
    kind: CredentialKind
    items: list[GrantOutcome]
    next_cursor: str | None = None
    complete: bool


class AgentGrantRecord(DTO):
    notebook: str
    record: AccessToken
    kind: CredentialKind


class AgentGrantFailure(DTO):
    notebook: str
    code: str


class AgentGrantList(DTO):
    items: list[AgentGrantRecord]
    next_cursor: str | None = None
    failures: list[AgentGrantFailure] = Field(default_factory=list)
    complete: bool


class AgentGrantRevokeSingle(DTO):
    notebook: str
    status: Literal["revoked", "absent"]


class AgentGrantRevokeBatch(DTO):
    items: list[GrantOutcome]
    next_cursor: str | None = None
    complete: bool


def _unavailable_problem(detail: str = "Notebook database is unavailable") -> Problem:
    return Problem(
        title="Notebook unavailable",
        status=503,
        code="notebook_unavailable",
        detail=detail,
    )


def _configuration_problem() -> Problem:
    return Problem(
        title="Notebook unavailable / 筆記本無法使用",
        status=503,
        code="notebook_configuration_unavailable",
        detail="Notebook configuration is unavailable / 筆記本設定無法使用",
    )


async def create_agent_token(
    reg: DatabaseRegistry, value: AgentTokenCreate, actor: str
) -> AgentTokenCreated:
    AgentTokenCreate.model_validate(value.model_dump())
    entries = await reg.entries()
    for grant in value.grants:
        if grant.notebook not in entries:
            raise APIError(404, "notebook_not_found", f"Unknown notebook: {grant.notebook}")

    minted = tokens.mint(value.kind)
    semaphore = asyncio.Semaphore(OWNER_CONCURRENCY)
    db_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
    session_refusals: set[str] = set()

    async def write_one(grant: AgentGrantSpec) -> GrantOutcome:
        committing = False
        try:
            key = db_identity(grant.notebook, entries.get(grant.notebook))
            async with db_locks[key], semaphore:
                async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
                    info = await reg.probe(grant.notebook)
                    if info.state != "ready":
                        if session_limit(info.error):
                            session_refusals.add(grant.notebook)
                            return GrantOutcome(
                                notebook=grant.notebook,
                                status="failed",
                                error=DatabaseSessionLimit().problem,
                            )
                        return GrantOutcome(
                            notebook=grant.notebook,
                            status="failed",
                            error=_unavailable_problem(f"Notebook database is {info.state}"),
                        )
                    local_name = grant.name if grant.name is not None else value.name
                    spec = TokenCreate(
                        name=local_name,
                        scopes=grant.scopes,
                        expires_at=grant.expires_at,
                        producer=grant.producer,
                    )
                    async with reg.connection(grant.notebook) as conn, transaction(conn):
                        status, record = await tokens.insert_grant(
                            conn,
                            token_id=minted.id,
                            token_hash=minted.token_hash,
                            kind=minted.kind,
                            value=spec,
                            check_existing=False,
                        )
                        if status == "created":
                            await audit.append(
                                conn,
                                actor,
                                "token.create",
                                target_kind="token",
                                target_id=record.id,
                            )
                        committing = True
                    return GrantOutcome(notebook=grant.notebook, status=status, record=record)
        except tokens.GrantConflictError:
            return GrantOutcome(
                notebook=grant.notebook,
                status="failed",
                error=Problem(
                    title="Grant conflict",
                    status=409,
                    code="grant_conflict",
                    detail="Destination notebook already has a conflicting or inactive grant",
                ),
            )
        except KeyError:
            return GrantOutcome(
                notebook=grant.notebook,
                status="failed",
                error=Problem(
                    title="Notebook not found",
                    status=404,
                    code="notebook_not_found",
                    detail=f"Unknown notebook: {grant.notebook}",
                ),
            )
        except asyncio.CancelledError:
            raise
        except MissingNotebookConfiguration:
            return GrantOutcome(
                notebook=grant.notebook,
                status="unknown" if committing else "failed",
                error=_configuration_problem(),
            )
        except Exception as exc:
            if session_limit(exc):
                session_refusals.add(grant.notebook)
                return GrantOutcome(
                    notebook=grant.notebook,
                    status="unknown" if committing else "failed",
                    error=DatabaseSessionLimit().problem,
                )
            logger.warning(
                "Agent token creation failed on %s: %s", grant.notebook, type(exc).__name__
            )
            return GrantOutcome(
                notebook=grant.notebook,
                status="unknown" if committing else "failed",
                error=_unavailable_problem(),
            )

    grant_slugs = [g.notebook for g in value.grants]
    tasks = [asyncio.create_task(write_one(g)) for g in value.grants]
    deadline = time.monotonic() + OWNER_REQUEST_TIMEOUT
    try:
        done, _ = (
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
            if tasks
            else (set(), set())
        )
    finally:
        still_running = await cancel_tasks(tasks, slugs=grant_slugs)

    outcomes: list[GrantOutcome] = []
    for grant, task in zip(value.grants, tasks, strict=True):
        if task in still_running or task not in done or not task.done() or task.cancelled():
            outcomes.append(
                GrantOutcome(
                    notebook=grant.notebook, status="unknown", error=_unavailable_problem()
                )
            )
            continue
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Agent token creation failed on %s: %s", grant.notebook, type(exc).__name__
            )
            outcomes.append(
                GrantOutcome(notebook=grant.notebook, status="failed", error=_unavailable_problem())
            )
        else:
            outcomes.append(task.result())

    complete = all(item.status in {"created", "unchanged"} for item in outcomes)
    if session_refusals and all(item.status == "failed" for item in outcomes):
        raise DatabaseSessionLimit()
    result = AgentTokenCreated(
        id=minted.id,
        token=minted.token,
        kind=minted.kind,
        items=outcomes,
        next_cursor=None,
        complete=complete,
    )
    result._session_limit = bool(session_refusals)
    return result


async def copy_agent_grant(
    reg: DatabaseRegistry,
    token_id: str,
    target_nb: str,
    value: AgentGrantCopy,
    actor: str,
) -> tuple[Literal["created", "unchanged"], AgentGrantRecord]:
    try:
        AgentGrantCopy.model_validate(value.model_dump())
        spec = TokenCreate(
            name=value.name,
            scopes=value.scopes,
            expires_at=value.expires_at,
            producer=value.producer,
        )
    except (tokens.GrantValidationError, ValidationError):
        raise APIError(
            422, "validation_error", "Grant specification does not match source token"
        ) from None
    entries = await reg.entries()
    if value.copy_from not in entries:
        raise APIError(404, "notebook_not_found", f"Unknown notebook: {value.copy_from}")
    if target_nb not in entries:
        raise APIError(404, "notebook_not_found", f"Unknown notebook: {target_nb}")

    # Sequential short connection 1: read and authorize source grant without holding transaction.
    try:
        async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
            src_info = await reg.probe(value.copy_from)
            if src_info.state != "ready":
                if session_limit(src_info.error):
                    raise DatabaseSessionLimit()
                raise APIError(
                    503, "notebook_unavailable", "Source notebook database is unavailable"
                )
            async with reg.connection(value.copy_from) as conn:
                material = await tokens.read_source_for_copy(conn, token_id)
                tokens.validate_grant_spec(spec, kind=material.kind)
    except KeyError:
        raise APIError(404, "token_not_found", f"Token not found: {token_id}") from None
    except tokens.TokenInactiveError:
        raise APIError(409, "token_inactive", "Source token grant is revoked or expired") from None
    except tokens.GrantValidationError:
        raise APIError(
            422, "validation_error", "Grant specification does not match source token"
        ) from None
    except (APIError, MissingNotebookConfiguration):
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from None
        logger.warning(
            "Agent token copy source failed on %s: %s", value.copy_from, type(exc).__name__
        )
        raise APIError(
            503, "notebook_unavailable", "Source notebook database is unavailable"
        ) from None

    # Sequential short connection 2: insert or verify idempotent replay in destination.
    try:
        async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
            dst_info = await reg.probe(target_nb)
            if dst_info.state != "ready":
                if session_limit(dst_info.error):
                    raise DatabaseSessionLimit()
                raise APIError(
                    503, "notebook_unavailable", "Destination notebook database is unavailable"
                )
            async with reg.connection(target_nb) as conn, transaction(conn):
                status, record = await tokens.insert_grant(
                    conn,
                    token_id=material.record.id,
                    token_hash=material.token_hash,
                    kind=material.kind,
                    value=spec,
                    check_existing=True,
                )
                if status == "created":
                    await audit.append(
                        conn,
                        actor,
                        "token.grant",
                        target_kind="token",
                        target_id=record.id,
                        detail={"role": "destination"},
                    )
    except tokens.GrantConflictError:
        raise APIError(
            409,
            "grant_conflict",
            "Destination notebook already has a conflicting or inactive grant",
        ) from None
    except tokens.GrantValidationError:
        raise APIError(
            422, "validation_error", "Grant specification does not match source token"
        ) from None
    except (APIError, MissingNotebookConfiguration):
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from None
        logger.warning(
            "Agent token copy destination failed on %s: %s", target_nb, type(exc).__name__
        )
        raise APIError(
            503, "notebook_unavailable", "Destination notebook database is unavailable"
        ) from None

    return status, AgentGrantRecord(notebook=target_nb, record=record, kind=material.kind)


async def list_agent_grants(reg: DatabaseRegistry, token_id: str) -> AgentGrantList:
    entries = await reg.entries()
    slugs = sorted(entries)
    semaphore = asyncio.Semaphore(OWNER_CONCURRENCY)
    db_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    async def read_one(slug: str) -> tuple[str, AgentGrantRecord | None, str | None]:
        try:
            key = db_identity(slug, entries.get(slug))
            async with db_locks[key], semaphore:
                async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
                    info = await reg.probe(slug)
                    if info.state != "ready":
                        if session_limit(info.error):
                            raise DatabaseSessionLimit()
                        return slug, None, "notebook_unavailable"
                    async with reg.connection(slug) as conn:
                        record = await tokens.get_by_id(conn, token_id)
                    if record is None:
                        return slug, None, None
                    return (
                        slug,
                        AgentGrantRecord(notebook=slug, record=record, kind=tokens.kind_of(record)),
                        None,
                    )
        except asyncio.CancelledError:
            raise
        except DatabaseSessionLimit:
            raise
        except MissingNotebookConfiguration:
            return slug, None, "notebook_configuration_unavailable"
        except Exception as exc:
            if session_limit(exc):
                raise DatabaseSessionLimit() from None
            logger.warning("Agent token grant lookup failed on %s: %s", slug, type(exc).__name__)
            return slug, None, "notebook_unavailable"

    tasks = [asyncio.create_task(read_one(slug)) for slug in slugs]
    deadline = time.monotonic() + OWNER_REQUEST_TIMEOUT
    try:
        done, _ = (
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
            if tasks
            else (set(), set())
        )
    finally:
        still_running = await cancel_tasks(tasks, slugs=slugs)

    results: list[tuple[str, AgentGrantRecord | None, str | None]] = []
    for slug, task in zip(slugs, tasks, strict=True):
        if task in still_running or task not in done or not task.done() or task.cancelled():
            results.append((slug, None, "notebook_unavailable"))
            continue
        exc = task.exception()
        if isinstance(exc, DatabaseSessionLimit):
            raise exc
        if exc is not None:
            logger.warning("Agent token grant lookup failed on %s: %s", slug, type(exc).__name__)
            results.append((slug, None, "notebook_unavailable"))
        else:
            results.append(task.result())

    items: list[AgentGrantRecord] = []
    failures: list[AgentGrantFailure] = []
    for slug, record, err_code in results:
        if record is not None:
            items.append(record)
        elif err_code is not None:
            failures.append(AgentGrantFailure(notebook=slug, code=err_code))

    complete = len(failures) == 0
    if complete and not items:
        raise APIError(404, "token_not_found", f"Token not found: {token_id}")
    return AgentGrantList(
        items=items,
        next_cursor=None,
        failures=failures,
        complete=complete,
    )


async def revoke_agent_grant_single(
    reg: DatabaseRegistry, token_id: str, nb: str, actor: str
) -> AgentGrantRevokeSingle:
    entries = await reg.entries()
    if nb not in entries:
        raise APIError(404, "notebook_not_found", f"Unknown notebook: {nb}")
    try:
        async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
            info = await reg.probe(nb)
            if info.state != "ready":
                if session_limit(info.error):
                    raise DatabaseSessionLimit()
                raise APIError(503, "notebook_unavailable", f"Notebook database is {info.state}")
            async with reg.connection(nb) as conn, transaction(conn):
                record, changed = await tokens.revoke_grant(conn, token_id)
                if changed:
                    await audit.append(
                        conn, actor, "token.revoke", target_kind="token", target_id=token_id
                    )
    except (APIError, MissingNotebookConfiguration):
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from None
        logger.warning("Agent token revoke failed on %s: %s", nb, type(exc).__name__)
        raise APIError(503, "notebook_unavailable", "Notebook database is unavailable") from None
    return AgentGrantRevokeSingle(notebook=nb, status="revoked" if record else "absent")


async def revoke_agent_grants_all(
    reg: DatabaseRegistry, token_id: str, actor: str
) -> AgentGrantRevokeBatch:
    entries = await reg.entries()
    slugs = sorted(entries)
    semaphore = asyncio.Semaphore(OWNER_CONCURRENCY)
    db_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    async def revoke_one(slug: str) -> GrantOutcome:
        committing = False
        try:
            key = db_identity(slug, entries.get(slug))
            async with db_locks[key], semaphore:
                async with asyncio.timeout(OWNER_OPERATION_TIMEOUT):
                    info = await reg.probe(slug)
                    if info.state != "ready":
                        if session_limit(info.error):
                            raise DatabaseSessionLimit()
                        return GrantOutcome(
                            notebook=slug,
                            status="failed",
                            error=_unavailable_problem(f"Notebook database is {info.state}"),
                        )
                    async with reg.connection(slug) as conn, transaction(conn):
                        record, changed = await tokens.revoke_grant(conn, token_id)
                        if changed:
                            await audit.append(
                                conn,
                                actor,
                                "token.revoke",
                                target_kind="token",
                                target_id=token_id,
                            )
                        committing = True
                    return GrantOutcome(
                        notebook=slug,
                        status="revoked" if record is not None else "absent",
                        record=record,
                    )
        except asyncio.CancelledError:
            raise
        except DatabaseSessionLimit:
            raise
        except MissingNotebookConfiguration:
            return GrantOutcome(
                notebook=slug,
                status="unknown" if committing else "failed",
                error=_configuration_problem(),
            )
        except Exception as exc:
            if session_limit(exc):
                raise DatabaseSessionLimit() from None
            logger.warning("Agent token revoke failed on %s: %s", slug, type(exc).__name__)
            return GrantOutcome(
                notebook=slug,
                status="unknown" if committing else "failed",
                error=_unavailable_problem(),
            )

    tasks = [asyncio.create_task(revoke_one(slug)) for slug in slugs]
    deadline = time.monotonic() + OWNER_REQUEST_TIMEOUT
    try:
        done, _ = (
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
            if tasks
            else (set(), set())
        )
    finally:
        still_running = await cancel_tasks(tasks, slugs=slugs)

    outcomes: list[GrantOutcome] = []
    for slug, task in zip(slugs, tasks, strict=True):
        if task in still_running or task not in done or not task.done() or task.cancelled():
            outcomes.append(
                GrantOutcome(notebook=slug, status="unknown", error=_unavailable_problem())
            )
            continue
        exc = task.exception()
        if isinstance(exc, DatabaseSessionLimit):
            raise exc
        if exc is not None:
            logger.warning("Agent token revoke failed on %s: %s", slug, type(exc).__name__)
            outcomes.append(
                GrantOutcome(notebook=slug, status="failed", error=_unavailable_problem())
            )
        else:
            outcomes.append(task.result())

    complete = all(item.status in {"revoked", "absent"} for item in outcomes)
    return AgentGrantRevokeBatch(items=outcomes, next_cursor=None, complete=complete)
