"""Owner-only HTTP endpoints for shared agent credentials across notebooks."""

from typing import Annotated

from fastapi import APIRouter, Path, Request, Response

from glm.api.deps import Owner, registry
from glm.auth.agent_tokens import (
    AgentGrantCopy,
    AgentGrantList,
    AgentGrantRecord,
    AgentGrantRevokeBatch,
    AgentGrantRevokeSingle,
    AgentTokenCreate,
    AgentTokenCreated,
    copy_agent_grant,
    create_agent_token,
    list_agent_grants,
    revoke_agent_grant_single,
    revoke_agent_grants_all,
)
from glm.dto import Problem

router = APIRouter(tags=["agent-tokens"])
Id = Annotated[str, Path(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")]


@router.post(
    "/agent-tokens",
    response_model=AgentTokenCreated,
    status_code=201,
    responses={
        200: {"model": AgentTokenCreated},
        503: {
            "model": AgentTokenCreated,
            "description": "Session capacity exhausted; a partial result retains the secret.",
            "content": {"application/problem+json": {"schema": Problem.model_json_schema()}},
        },
    },
)
async def create(
    request: Request,
    response: Response,
    value: AgentTokenCreate,
    actor: Owner,
) -> AgentTokenCreated:
    response.headers["Cache-Control"] = "no-store"
    result = await create_agent_token(registry(request), value, actor)
    response.status_code = 503 if result._session_limit else 201 if result.complete else 200
    if result._session_limit:
        response.headers["Retry-After"] = "30"
    return result


@router.put(
    "/agent-tokens/{id}/grants/{nb}",
    response_model=AgentGrantRecord,
    status_code=201,
    responses={200: {"model": AgentGrantRecord}},
)
async def put_grant(
    request: Request,
    response: Response,
    id: Id,
    nb: str,
    value: AgentGrantCopy,
    actor: Owner,
) -> AgentGrantRecord:
    response.headers["Cache-Control"] = "no-store"
    status, record = await copy_agent_grant(registry(request), id, nb, value, actor)
    response.status_code = 201 if status == "created" else 200
    return record


@router.get("/agent-tokens/{id}/grants", response_model=AgentGrantList)
async def get_grants(
    request: Request,
    response: Response,
    id: Id,
    actor: Owner,
) -> AgentGrantList:
    response.headers["Cache-Control"] = "no-store"
    return await list_agent_grants(registry(request), id)


@router.delete("/agent-tokens/{id}/grants/{nb}", response_model=AgentGrantRevokeSingle)
async def delete_grant(
    request: Request,
    response: Response,
    id: Id,
    nb: str,
    actor: Owner,
) -> AgentGrantRevokeSingle:
    response.headers["Cache-Control"] = "no-store"
    return await revoke_agent_grant_single(registry(request), id, nb, actor)


@router.delete("/agent-tokens/{id}/grants", response_model=AgentGrantRevokeBatch)
async def delete_all_grants(
    request: Request,
    response: Response,
    id: Id,
    actor: Owner,
) -> AgentGrantRevokeBatch:
    response.headers["Cache-Control"] = "no-store"
    return await revoke_agent_grants_all(registry(request), id, actor)
