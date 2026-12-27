from fastapi import APIRouter, Request

from glm.api.deps import Owner, registry
from glm.dto import Health
from glm.ops.doctor import Doctor, Report
from glm.ops.version import identity

router = APIRouter()
prefix = ""


@router.get("/health", response_model=Health)
async def root_health() -> Health:
    return Health()


@router.get("/api/v1/system/doctor", response_model=Report)
async def doctor(request: Request, actor: Owner, notebook: str | None = None) -> Report:
    # No model calls from GET; explicit paid probes belong to glm doctor --models.
    if request.headers.get("x-glm-doctor-probe") == "1":
        return Report(version=identity())
    reg = registry(request)
    return await Doctor(reg.settings, registry=reg).run(notebook)
