"""Browser-only endpoints, discovered alongside the foundation routers."""

import asyncio
import logging
import time

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, SecretStr

from glm.api.auth_delay import mark_attempt
from glm.api.deps import Owner, database_unavailable, registry
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.usage import record_usage
from glm.archive.errors import ArchiveError
from glm.archive.restore import clear_restore_mark
from glm.archive.settings import ArchiveSettings
from glm.auth import grants
from glm.auth.owner import matches_owner
from glm.browser.session import COOKIE, Claims, cookie_claims, require_browser_header, signer
from glm.db import migrations
from glm.db.registry import (
    MissingNotebookConfiguration,
    entries_within,
    finish_within,
    request_deadline,
)
from glm.db.sql import session_limit
from glm.dto import RequestBody, StorageStats
from glm.store import archive as archive_store
from glm.store import browser, stats, tokens

router = APIRouter()


OWNER_SCOPES = sorted(tokens.ALLOWED_SCOPES - {"ingest"})


class SignIn(RequestBody):
    token: SecretStr
    notebook: str | None = Field(default=None, min_length=1, max_length=200)


class SessionInfo(BaseModel):
    authenticated: bool
    auth_disabled: bool
    actor: str | None = None
    notebook: str | None = None
    scopes: list[str] = Field(default_factory=list)


@router.get("/session", response_model=SessionInfo)
async def get_session(request: Request, response: Response) -> SessionInfo:
    response.headers["Cache-Control"] = "no-store"
    reg = registry(request)
    if reg.settings.auth_disabled:
        return SessionInfo(
            authenticated=True,
            auth_disabled=True,
            actor="user:local",
            scopes=list(OWNER_SCOPES),
        )
    claims = cookie_claims(request)
    scopes: list[str] = []
    if claims and claims.kind == "owner":
        scopes = list(OWNER_SCOPES)
    elif claims and claims.kind == "token":
        if not claims.notebook or not claims.token_id or claims.notebook not in await reg.entries():
            claims = None
        else:
            try:
                info = await reg.probe(claims.notebook)
                if info.state != "ready":
                    if session_limit(info.error):
                        raise DatabaseSessionLimit()
                    claims = None
                else:
                    async with reg.connection(claims.notebook) as conn:
                        token = await browser.session_token(conn, claims.token_id)
                    if not token:
                        claims = None
                    else:
                        scopes = list(token.scopes)
            except asyncio.CancelledError:
                raise
            except MissingNotebookConfiguration:
                raise
            except Exception as exc:
                if session_limit(exc):
                    raise DatabaseSessionLimit() from exc
                logging.getLogger(__name__).warning(
                    "Browser session check unavailable (%s)", type(exc).__name__
                )
                claims = None
    return SessionInfo(
        authenticated=claims is not None,
        auth_disabled=False,
        actor=claims.actor if claims else None,
        notebook=claims.notebook if claims else None,
        scopes=scopes if claims else [],
    )


@router.post("/session", response_model=SessionInfo)
async def sign_in(value: SignIn, request: Request, response: Response) -> SessionInfo:
    reg = registry(request)
    plaintext = value.token.get_secret_value()
    is_owner = matches_owner(reg.settings.owner_token, plaintext.encode())
    require_browser_header(request)
    session = signer(request)
    mark_attempt(request, restricted=not is_owner and plaintext.startswith(tokens.INGEST_PREFIX))
    claims = None
    scopes: list[str] = []
    expiry = int(time.time()) + session.settings.session_seconds
    if is_owner:
        claims = Claims(kind="owner", actor="user:owner", expires=expiry)
        scopes = list(OWNER_SCOPES)
    else:
        if plaintext.startswith(tokens.INGEST_PREFIX):
            raise APIError(
                403, "insufficient_scope", "Publisher credentials require the publish API"
            )
        entries = await reg.entries()
        if value.notebook is not None and value.notebook not in entries:
            raise APIError(401, "unauthorized", "Invalid or expired access token")
        if value.notebook is not None and grants.STANDARD_TOKEN_PATTERN.fullmatch(plaintext):
            await reg.pool(value.notebook)
        targets = [value.notebook] if value.notebook is not None else None
        deadline = time.monotonic() + grants.REQUEST_DEADLINE_SECONDS
        survey = await grants.verify_secret_across(
            reg,
            plaintext,
            slugs=targets,
            deadline=deadline,
            require_ready=True,
        )
        for slug in sorted(survey.grants):
            grant = survey.grants[slug]
            assert grant.token is not None
            record_usage(request, slug, grant.token)
            claims = Claims(
                kind="token",
                actor=grant.actor,
                notebook=slug,
                token_id=grant.token.id,
                expires=expiry,
            )
            scopes = list(grant.scopes)
            break
        if claims is None and survey.configuration_unavailable:
            raise MissingNotebookConfiguration("notebook")
        if claims is None and survey.session_limit:
            raise DatabaseSessionLimit()
    if claims is None:
        raise APIError(401, "unauthorized", "Invalid or expired access token")
    response.set_cookie(
        COOKIE,
        session.encode(claims),
        max_age=session.settings.session_seconds,
        httponly=True,
        secure=session.settings.session_secure,
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return SessionInfo(
        authenticated=True,
        auth_disabled=False,
        actor=claims.actor,
        notebook=claims.notebook,
        scopes=scopes,
    )


@router.delete("/session", status_code=204)
async def sign_out(request: Request, response: Response) -> None:
    require_browser_header(request)
    response.delete_cookie(
        COOKIE,
        path="/",
        httponly=True,
        secure=signer(request).settings.session_secure,
        samesite="strict",
    )
    response.headers["Cache-Control"] = "no-store"


@router.post("/notebooks/{nb}/migrate")
async def migrate_notebook(request: Request, nb: str, actor: Owner) -> dict[str, list[int]]:
    reg = registry(request)
    try:
        async with reg.connection(nb) as conn:
            applied = await migrations.migrate(conn)
    except ArchiveError as exc:
        raise APIError(exc.status, exc.code, exc.detail) from exc
    except TimeoutError as exc:
        raise database_unavailable(exc) from exc
    reg.invalidate(nb)
    return {"applied": applied}


@router.post("/notebooks/{nb}/archive/restore-clear")
async def clear_notebook_restore_mark(request: Request, nb: str, actor: Owner) -> dict[str, object]:
    if "authorization" not in request.headers:
        require_browser_header(request)
    reg = registry(request)
    if nb not in await reg.entries():
        raise APIError(404, "notebook_not_found", f"Unknown notebook {nb!r}")
    try:
        async with archive_store.session(reg, nb, call_timeout=60) as conn:
            mark = await archive_store.restore_mark(conn)
            if mark is not None and mark.get("phase") == "migrating":
                age = float(mark.get("age_seconds") or 0)
                cfg = ArchiveSettings()
                if (
                    mark.get("state") not in ("restoring", "migrating")
                    or age >= cfg.running_seconds
                ):
                    await migrations.migrate(conn)
        result = await clear_restore_mark(reg, nb)
    except ArchiveError as exc:
        raise APIError(exc.status, exc.code, exc.detail) from exc
    archive_runs = getattr(request.app.state, "archive_runs", None)
    if archive_runs is not None and not archive_runs.running(nb):
        archive_runs.runs.pop(nb, None)
    return result


@router.get(
    "/notebook-storage",
    response_model=dict[str, StorageStats | None],
    responses={
        200: {
            "headers": {
                "X-GLM-Notebook-Error": {
                    "description": "Notebook configuration unavailable / 筆記本設定無法使用",
                    "schema": {
                        "type": "string",
                        "enum": ["notebook_configuration_unavailable"],
                    },
                }
            }
        }
    },
)
async def notebook_storage(
    request: Request, response: Response, actor: Owner
) -> dict[str, StorageStats | None]:
    reg = registry(request)
    deadline = request_deadline()
    entries = await entries_within(reg, deadline)
    configuration_unavailable: set[str] = set()
    capacity_unavailable: set[str] = set()

    async def measure(slug: str) -> StorageStats | None:
        try:
            info = await reg.probe(slug)
            if info.state != "ready":
                if session_limit(info.error):
                    capacity_unavailable.add(slug)
                return None
            async with reg.connection(slug) as conn:
                return await stats.get(conn, entries[slug].quota_gb)
        except asyncio.CancelledError:
            raise
        except MissingNotebookConfiguration:
            configuration_unavailable.add(slug)
            return None
        except Exception as exc:
            if session_limit(exc):
                capacity_unavailable.add(slug)
            # The registry card reports connectivity; one outage must not hide other cards.
            logging.getLogger(__name__).warning(
                "Notebook storage check failed: %s (%s)", slug, type(exc).__name__
            )
            return None

    tasks = {
        slug: asyncio.create_task(measure(slug), name=f"glm-storage-{slug}") for slug in entries
    }
    still = await finish_within(tasks, deadline=deadline)
    measured: dict[str, StorageStats | None] = {}
    completed: set[str] = set()
    for slug, task in tasks.items():
        if task in still or not task.done() or task.cancelled() or task.exception() is not None:
            measured[slug] = None
        else:
            completed.add(slug)
            measured[slug] = task.result()
    if capacity_unavailable & completed:
        raise DatabaseSessionLimit()
    if configuration_unavailable & completed:
        response.headers["X-GLM-Notebook-Error"] = "notebook_configuration_unavailable"
    return measured
