"""Notebook resolution, owner/notebook bearer authentication and transactional connections."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated

import oracledb
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from glm.api.auth_delay import mark_attempt
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.usage import record_usage
from glm.auth.owner import matches_owner_header
from glm.browser.session import cookie_claims
from glm.db.registry import DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import DATABASE_UNAVAILABLE_MESSAGE, Connection, session_limit, transaction
from glm.dto import DatabaseInfo
from glm.store import browser, tokens

logger = logging.getLogger(__name__)
REFUSED = "Invalid or expired notebook token"


class OwnerBearer(HTTPBearer):
    async def __call__(self, request: HTTPConnection) -> HTTPAuthorizationCredentials | None:
        header = request.headers.get("authorization", "")
        reg: DatabaseRegistry = request.app.state.registry
        if matches_owner_header(reg.settings.owner_token, header.encode("latin1")):
            return HTTPAuthorizationCredentials(
                scheme="Bearer", credentials=header.partition(" ")[2]
            )
        return await super().__call__(request)


bearer = OwnerBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def registry(request: Request) -> DatabaseRegistry:
    return request.app.state.registry


def owner_actor(request: Request, credentials: HTTPAuthorizationCredentials | None) -> str | None:
    """The owner's identity when the request proves it, without touching a database."""
    if credentials:
        mark_attempt(request)
    settings = registry(request).settings
    if settings.auth_disabled:
        return "user:local"
    if credentials and matches_owner_header(
        settings.owner_token, request.headers.get("authorization", "").encode("latin1")
    ):
        return "user:owner"
    if credentials is None:
        claims = cookie_claims(request)
        if claims and claims.kind == "owner":
            return claims.actor
    return None


def database_unavailable(exc: TimeoutError) -> APIError:
    logger.warning("Database operation timed out", exc_info=exc)
    return APIError(503, "database_error", DATABASE_UNAVAILABLE_MESSAGE, title="Database error")


async def owner(request: Request, credentials: Credentials) -> str:
    actor = owner_actor(request, credentials)
    if actor is None:
        # A signed notebook session cannot have owner authority, even if its token was revoked.
        # Refuse its claims without opening the notebook; scoped routes still verify the token.
        claims = cookie_claims(request) if credentials is None else None
        if claims and claims.kind == "token":
            raise APIError(403, "insufficient_scope", "Owner authority is required")
        raise APIError(401, "unauthorized", "A valid owner token is required")
    return actor


async def presented(request: Request, nb: str, credentials: Credentials) -> bool:
    """Whether the caller is the owner. A caller that presents nothing for this notebook is
    refused here, before the notebook is looked up: without credentials there is nothing to
    learn about which notebooks exist or what state their databases are in."""
    if owner_actor(request, credentials) is not None:
        return True
    claims = cookie_claims(request) if credentials is None else None
    if credentials is None and (not claims or claims.notebook != nb):
        raise APIError(401, "unauthorized", REFUSED)
    return False


async def ready(request: Request, nb: str) -> DatabaseInfo:
    """The notebook's database, or the reason it cannot be used.

    Only the owner is told that a notebook does not exist and what the connection attempt
    saw. A notebook token that cannot be verified, because the notebook is unknown or its
    database is down, gets exactly the answer an invalid token gets. Missing notebook
    configuration remains a distinct error."""
    reg = registry(request)
    is_owner = owner_actor(request, await bearer(request)) is not None
    if nb not in await reg.entries():
        if not is_owner:
            raise APIError(401, "unauthorized", REFUSED)
        raise APIError(404, "notebook_not_found", f"Unknown notebook: {nb}")
    try:
        info = await reg.probe(nb)
    except MissingNotebookConfiguration:
        raise
    except (oracledb.Error, TimeoutError, OSError) as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from None
        if is_owner:
            raise
        logger.warning(
            "Notebook authentication unavailable: %s (%s)",
            nb,
            getattr(exc.args[0] if exc.args else None, "full_code", type(exc).__name__),
        )
        raise APIError(401, "unauthorized", REFUSED) from None
    if info.state == "unreachable" and session_limit(info.error):
        raise DatabaseSessionLimit()
    if info.state != "ready" and not is_owner:
        logger.warning(
            "Notebook authentication unavailable: %s state=%s reason=%s", nb, info.state, info.error
        )
        raise APIError(401, "unauthorized", REFUSED)
    if info.state == "unreachable":
        raise APIError(
            503,
            "database_unreachable",
            (info.error if is_owner else None) or "Notebook database is unreachable",
        )
    if info.state != "ready":
        raise APIError(409, f"database_{info.state}", f"Notebook database is {info.state}")
    return info


def scope(required: str) -> Callable[..., Awaitable[str]]:
    async def authorize(request: Request, nb: str, credentials: Credentials) -> str:
        reg = registry(request)
        actor = owner_actor(request, credentials)
        if actor is not None:
            return actor
        await presented(request, nb, credentials)
        claims = cookie_claims(request) if credentials is None else None
        await ready(request, nb)
        try:
            async with reg.connection(nb) as conn:
                if credentials:
                    token = await tokens.verify(conn, credentials.credentials, record_use=False)
                else:
                    token = (
                        await browser.session_token(conn, claims.token_id or "") if claims else None
                    )
        except MissingNotebookConfiguration:
            raise
        except (oracledb.Error, TimeoutError, OSError, KeyError) as exc:
            if session_limit(exc):
                raise DatabaseSessionLimit() from None
            logger.warning(
                "Notebook token check failed: %s (%s)",
                nb,
                getattr(exc.args[0] if exc.args else None, "full_code", type(exc).__name__),
            )
            raise APIError(401, "unauthorized", REFUSED) from None
        if token is None:
            raise APIError(401, "unauthorized", REFUSED)
        if "ingest" in token.scopes or required not in token.scopes:
            raise APIError(403, "insufficient_scope", f"Token requires the {required} scope")
        record_usage(request, nb, token)
        return f"token:{token.id}"

    return authorize


@asynccontextmanager
async def notebook_transaction(request: Request, nb: str) -> AsyncIterator[Connection]:
    """Use inside an authorized handler when commit must precede the response."""
    await ready(request, nb)
    async with registry(request).connection(nb) as conn, transaction(conn):
        yield conn


async def connection(
    request: Request, nb: str, _: Annotated[bool, Depends(presented)]
) -> AsyncIterator[Connection]:
    """Resolve readiness and yield a short transaction; never use across an SSE or LLM call."""
    async with notebook_transaction(request, nb) as conn:
        yield conn


DB = Annotated[Connection, Depends(connection)]
ReadActor = Annotated[str, Depends(scope("read"))]
WriteActor = Annotated[str, Depends(scope("write"))]
JobsActor = Annotated[str, Depends(scope("jobs"))]
TokensActor = Annotated[str, Depends(scope("tokens"))]
Owner = Annotated[str, Depends(owner)]
