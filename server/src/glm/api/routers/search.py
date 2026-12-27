"""Federated search HTTP router (`POST /api/v1/search`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from glm.api.routers.answers import service
from glm.auth import grants
from glm.retrieve.federated import (
    FederatedSearchRequest,
    FederatedSearchResult,
    search_http,
    verify_search_bearer,
)

router = APIRouter(tags=["search"])


@router.post("/search", response_model=FederatedSearchResult)
async def federated_search(
    request: Request,
    response: Response,
    survey: Annotated[grants.GrantSurvey, Depends(verify_search_bearer)],
    body: FederatedSearchRequest,
) -> FederatedSearchResult:
    response.headers["Cache-Control"] = "no-store"
    return await search_http(request, service(request), body, survey=survey)
