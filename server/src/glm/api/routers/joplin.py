import logging
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Query, Request

from glm.api.deps import DB, ReadActor, TokensActor, WriteActor, ready, registry
from glm.api.errors import APIError
from glm.db.sql import transaction
from glm.dto import JsonObject, NotebookPatch, RequestBody
from glm.joplin import management
from glm.joplin.io import BodyTooLarge, receive
from glm.joplin.settings import JoplinSettings
from glm.store import audit, blobs, jobs, notebook
from glm.store import joplin as store

router = APIRouter(prefix="/notebooks/{nb}/joplin", tags=["Joplin"])


def base(request: Request) -> str:
    return JoplinSettings().public_url or str(request.base_url).rstrip("/")


@router.get("")
async def status(request: Request, nb: str, actor: ReadActor, conn: DB) -> JsonObject:
    return await management.status(conn, nb, base(request))


@router.post("/enable")
async def enable(request: Request, nb: str, actor: TokensActor, conn: DB) -> JsonObject:
    return await management.enable(conn, nb, base(request))


@router.post("/disable")
async def disable(actor: TokensActor, conn: DB) -> JsonObject:
    return await management.disable(conn)


@router.post("/reproject")
async def reproject(actor: WriteActor, conn: DB) -> JsonObject:
    await store.state(conn, lock=True)
    await store.mark_all(conn)
    return {"queued": True}


class Wipe(RequestBody):
    confirm: str


@router.delete("/items")
async def wipe(nb: str, body: Wipe, actor: TokensActor, conn: DB) -> JsonObject:
    if body.confirm != nb:
        raise APIError(422, "confirmation_required", "confirm must equal the notebook slug")
    await store.wipe(conn, uuid4().hex)
    await audit.append(conn, actor, "joplin.wipe")
    return {
        "enabled": False,
        "old_url_retired": True,
        "instructions": {"en": management.EN, "zh-TW": management.ZH},
    }


class Exclusions(RequestBody):
    folders: list[str]


@router.put("/exclusions")
async def exclusions(body: Exclusions, actor: WriteActor, conn: DB) -> JsonObject:
    await store.state(conn, lock=True)
    await notebook.update(conn, NotebookPatch(settings={"joplin_excluded_folders": body.folders}))
    await store.mark_all(conn)
    return {"excluded_folders": body.folders}


@router.post("/import", status_code=202)
async def import_jex(
    request: Request,
    nb: str,
    actor: WriteActor,
    folder: Annotated[list[str] | None, Query()] = None,
    dry_run: bool = False,
) -> JsonObject:
    await ready(request, nb)
    settings = JoplinSettings()
    try:
        uploaded = await receive(request.stream(), settings.joplin_import_mb * 1024 * 1024)
    except BodyTooLarge as exc:
        logging.getLogger(__name__).warning("Joplin import too large", exc_info=exc)
        raise APIError(
            413,
            "upload_too_large",
            "File exceeds the configured upload limit / 檔案超過上傳大小限制",
        ) from exc
    with uploaded as file:

        async def parts():
            while part := file.read(1024 * 1024):
                yield part

        async with registry(request).connection(nb) as conn, transaction(conn):
            raw = await blobs.put(conn, parts(), "application/x-tar")
            job = await jobs.enqueue(
                conn,
                "joplin.import",
                {"raw_sha256": raw.sha256, "folders": folder or [], "dry_run": dry_run},
                created_by=actor,
            )
    return {"job_id": job.id}
