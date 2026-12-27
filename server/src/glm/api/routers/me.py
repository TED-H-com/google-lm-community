"""Holder notebook discovery for standard and owner bearer credentials."""

from fastapi import APIRouter, Request, Response

from glm.api.usage import record_usage
from glm.auth import grants
from glm.dto import DTO, UTCDateTime

router = APIRouter(tags=["me"])


class HolderNotebook(DTO):
    slug: str
    scopes: list[str]
    expires_at: UTCDateTime | None = None


class HolderNotebookList(DTO):
    items: list[HolderNotebook]
    next_cursor: str | None = None
    unchecked: int = 0


@router.get("/me/notebooks", response_model=HolderNotebookList)
async def list_my_notebooks(request: Request, response: Response) -> HolderNotebookList:
    response.headers["Cache-Control"] = "no-store"
    survey = await grants.verify_bearer(request)
    items: list[HolderNotebook] = []
    for slug in sorted(survey.grants):
        grant = survey.grants[slug]
        if grant.token is not None:
            record_usage(request, slug, grant.token)
        items.append(
            HolderNotebook(
                slug=slug,
                scopes=list(grant.scopes),
                expires_at=grant.expires_at,
            )
        )
    return HolderNotebookList(
        items=items,
        next_cursor=None,
        unchecked=survey.unchecked,
    )
