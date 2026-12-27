"""Owner-only cloud discovery and start. No create, stop, wallet or delete HTTP routes."""

import logging

from fastapi import APIRouter, Request

from glm.api.deps import Owner, registry
from glm.api.errors import APIError
from glm.cloud.models import (
    PUBLIC_CLOUD_FAILURE,
    CloudDatabase,
    CloudError,
    PaidStartRefused,
    ProfileInfo,
)
from glm.cloud.service import CloudService
from glm.dto import Page

router = APIRouter()


def service(request: Request) -> CloudService:
    return CloudService(registry(request))


@router.get("/cloud/profiles", response_model=Page[ProfileInfo])
async def profiles(
    request: Request,
    actor: Owner,
    profile: str | None = None,
    names_only: bool = False,
) -> Page[ProfileInfo]:
    try:
        return Page(items=await service(request).profiles(profile, names_only=names_only))
    except CloudError as exc:
        logging.getLogger(__name__).warning("Cloud profiles failed", exc_info=exc)
        raise APIError(503, exc.code, PUBLIC_CLOUD_FAILURE) from exc


@router.get("/cloud/databases", response_model=Page[CloudDatabase])
async def databases(
    request: Request, actor: Owner, profile: str | None = None, all_compartments: bool = False
) -> Page[CloudDatabase]:
    try:
        return Page(items=await service(request).databases(profile, all_compartments))
    except CloudError as exc:
        logging.getLogger(__name__).warning("Cloud database listing failed", exc_info=exc)
        raise APIError(503, exc.code, PUBLIC_CLOUD_FAILURE) from exc


@router.post("/notebooks/{nb}/cloud/start", response_model=CloudDatabase)
async def start(request: Request, nb: str, actor: Owner, allow_paid: bool = False) -> CloudDatabase:
    try:
        return await service(request).change_state(nb, "start", allow_paid=allow_paid)
    except PaidStartRefused as exc:
        raise APIError(
            409,
            "cloud_start_failed",
            str(exc),
            problem_type="urn:google-lm:cloud:paid-start-refused",
        ) from exc
    except CloudError as exc:
        logging.getLogger(__name__).warning("Cloud start failed", exc_info=exc)
        raise APIError(409, "cloud_start_failed", PUBLIC_CLOUD_FAILURE) from exc
    except TimeoutError as exc:
        logging.getLogger(__name__).warning("Cloud start timed out", exc_info=exc)
        raise APIError(
            504,
            "cloud_start_timeout",
            "Cloud start timed out; check status before retrying "
            "/ 雲端啟動逾時，請先檢查狀態再重試",
        ) from exc
