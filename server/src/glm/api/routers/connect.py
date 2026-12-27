from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response

from glm.api.deps import ReadActor, ready, registry
from glm.api.errors import APIError
from glm.api.routers.answers import service
from glm.dto import now
from glm.mcp.auth import Access
from glm.mcp.connect import ConnectionHelp, recipes
from glm.mcp.settings import MCPSettings
from glm.mcp.tools import Tools
from glm.store import tokens

router = APIRouter()


@router.get("/notebooks/{nb}/connect", response_model=ConnectionHelp)
async def connect(
    request: Request,
    response: Response,
    nb: str,
    actor: ReadActor,
    new_token: Annotated[str | None, Header(alias="X-GLM-Connect-Token")] = None,
) -> ConnectionHelp:
    await ready(request, nb)
    secret = "<YOUR_NOTEBOOK_TOKEN>"
    if new_token:
        async with registry(request).connection(nb) as conn:
            token = await tokens.verify(conn, new_token, record_use=False)
        if (
            not token
            or token.created_at < now() - timedelta(minutes=5)
            or "read" not in token.scopes
        ):
            raise APIError(
                400,
                "invalid_new_token",
                "Pass a read token created in this notebook within five minutes",
            )
        secret = new_token
    response.headers["Cache-Control"] = "no-store"
    return recipes(nb, MCPSettings().public_url or str(request.base_url).rstrip("/"), secret)


@router.get("/notebooks/{nb}/connect/passages/{chunk_id}", response_model=dict[str, Any])
async def passage(request: Request, nb: str, chunk_id: str, actor: ReadActor) -> dict[str, Any]:
    await ready(request, nb)

    async def progress(message: str) -> None:
        pass

    tools = Tools(service(request), {nb: Access(actor, "browser", frozenset({"read"}))})
    return await tools.call("read_passage", nb, {"chunk_id": chunk_id}, "browser", progress)
