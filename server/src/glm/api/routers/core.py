"""Foundation HTTP routes; extension routers export their own APIRouter alongside this file."""

from typing import Annotated

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse

from glm.api.deps import (
    DB,
    JobsActor,
    Owner,
    ReadActor,
    TokensActor,
    WriteActor,
    database_unavailable,
    registry,
)
from glm.api.errors import DatabaseSessionLimit
from glm.db import lifecycle
from glm.db.sql import session_limit
from glm.dto import (
    AccessToken,
    CreatedToken,
    DatabaseInfo,
    Health,
    InitRequest,
    Job,
    JobState,
    Notebook,
    NotebookPatch,
    Page,
    StorageStats,
    TokenCreate,
)
from glm.jobs.registry import discover
from glm.store import audit, jobs, notebook, stats, tokens

router = APIRouter()
Id = Annotated[str, Path(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")]
Limit = Annotated[int, Query(ge=1, le=200)]
Cursor = Annotated[str | None, Query(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")]


@router.get("/health", response_model=Health)
async def health() -> Health:
    return Health()


@router.get("/openapi.json", include_in_schema=False)
async def schema(request: Request, actor: Owner) -> JSONResponse:
    """The description of this API, for the owner. Clients are generated from it."""
    return JSONResponse(request.app.openapi(), headers={"Cache-Control": "no-store"})


@router.get("/notebooks", response_model=Page[DatabaseInfo])
async def notebooks(
    request: Request, actor: Owner, limit: Limit = 50, cursor: str | None = None
) -> Page[DatabaseInfo]:
    """Registry pagination uses notebook slugs as cursors (not notebook row ULIDs)."""
    items = sorted(await registry(request).list(), key=lambda x: x.slug)
    if any(session_limit(item.error) for item in items):
        raise DatabaseSessionLimit()
    if cursor:
        items = [item for item in items if item.slug > cursor]
    return Page(
        items=items[:limit], next_cursor=items[limit - 1].slug if len(items) > limit else None
    )


@router.get("/notebooks/{nb}", response_model=Notebook)
async def get_notebook(actor: ReadActor, conn: DB) -> Notebook:
    result = await notebook.get(conn)
    assert result is not None
    return result


@router.patch("/notebooks/{nb}", response_model=Notebook)
async def patch_notebook(value: NotebookPatch, actor: WriteActor, conn: DB) -> Notebook:
    result = await notebook.update(conn, value)
    await audit.append(conn, actor, "notebook.update", target_kind="notebook", target_id=result.id)
    return result


@router.post("/notebooks/{nb}/init", response_model=Notebook)
async def init_notebook(request: Request, nb: str, value: InitRequest, actor: Owner) -> Notebook:
    try:
        return await lifecycle.initialize(registry(request), nb, value.title, value.embedding)
    except TimeoutError as exc:
        raise database_unavailable(exc) from exc


@router.get("/notebooks/{nb}/stats", response_model=StorageStats)
async def storage(request: Request, nb: str, actor: ReadActor, conn: DB) -> StorageStats:
    entry = (await registry(request).entries())[nb]
    return await stats.get(conn, entry.quota_gb)


@router.get("/notebooks/{nb}/jobs", response_model=Page[Job])
async def list_jobs(
    actor: ReadActor,
    conn: DB,
    state: JobState | None = None,
    limit: Limit = 50,
    cursor: Cursor = None,
) -> Page[Job]:
    return await jobs.list_jobs(
        conn, state=state, limit=limit, cursor=cursor, supported_kinds=discover().keys()
    )


@router.get("/notebooks/{nb}/jobs/{id}", response_model=Job)
async def get_job(id: Id, actor: ReadActor, conn: DB) -> Job:
    result = await jobs.get(conn, id)
    if result is None:
        raise KeyError(id)
    return result


@router.post("/notebooks/{nb}/jobs/{id}/cancel", response_model=Job)
async def cancel_job(id: Id, actor: JobsActor, conn: DB) -> Job:
    result = await jobs.cancel(conn, id)
    await audit.append(conn, actor, "job.cancel", target_kind="job", target_id=id)
    return result


@router.get("/notebooks/{nb}/tokens", response_model=Page[AccessToken])
async def list_tokens(
    actor: TokensActor, conn: DB, limit: Limit = 50, cursor: Cursor = None
) -> Page[AccessToken]:
    return await tokens.list_tokens(conn, limit=limit, cursor=cursor)


@router.post("/notebooks/{nb}/tokens", response_model=CreatedToken, status_code=201)
async def create_token(value: TokenCreate, actor: TokensActor, conn: DB) -> CreatedToken:
    result = await tokens.create(conn, value)
    await audit.append(conn, actor, "token.create", target_kind="token", target_id=result.record.id)
    return result


@router.delete("/notebooks/{nb}/tokens/{id}", response_model=AccessToken)
async def revoke_token(id: Id, actor: TokensActor, conn: DB) -> AccessToken:
    result, changed = await tokens.revoke_grant(conn, id)
    if result is None:
        raise KeyError(id)
    if changed:
        await audit.append(conn, actor, "token.revoke", target_kind="token", target_id=id)
    return result
