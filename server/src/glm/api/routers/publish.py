"""Content-free publication receipts, isolated from ordinary source routes."""

import asyncio
from typing import Annotated

import oracledb
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from glm.api.deps import REFUSED, Credentials, ready, registry
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.usage import record_usage
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import session_limit, transaction
from glm.dto import AccessToken, Page
from glm.ingest import publish_service, publish_upload
from glm.ingest.extract import normalize
from glm.ingest.publish_models import (
    CurrentStatus,
    DocumentStatus,
    ProducerInfo,
    Receipt,
    Status,
    TextDeclaration,
)
from glm.ingest.publish_settings import PublishSettings
from glm.store import publish, tokens

router = APIRouter(prefix="/notebooks/{nb}/publish", tags=["publish"])
KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,199}$"
Key = Annotated[str, Path(pattern=KEY_PATTERN)]
ReceiptID = Annotated[str, Path(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")]
Limit = Annotated[int, Query(ge=1, le=500)]
Cursor = Annotated[str | None, Query(pattern=KEY_PATTERN)]


async def publisher(request: Request, nb: str, credentials: Credentials) -> AccessToken:
    if not credentials or not credentials.credentials.startswith(tokens.INGEST_PREFIX):
        raise APIError(401, "unauthorized", REFUSED)
    await ready(request, nb)
    try:
        async with registry(request).connection(nb) as conn:
            token = await tokens.verify(conn, credentials.credentials, record_use=False)
    except MissingNotebookConfiguration:
        raise
    except (oracledb.Error, TimeoutError, OSError, KeyError) as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from None
        raise APIError(401, "unauthorized", REFUSED) from None
    if token is None or token.scopes != ["ingest"] or token.producer_id is None:
        raise APIError(401, "unauthorized", REFUSED)
    record_usage(request, nb, token)
    return token


Publisher = Annotated[AccessToken, Depends(publisher)]


def reply(outcome: publish.Outcome) -> JSONResponse:
    return JSONResponse(
        outcome.body,
        status_code=outcome.status,
        media_type="application/problem+json" if outcome.status >= 400 else "application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.put("/documents/{doc_key}", status_code=202, response_model=Receipt)
async def put(
    request: Request,
    nb: str,
    doc_key: Key,
    token: Publisher,
    fence: Annotated[bool, Query()] = False,
) -> JSONResponse:
    settings = PublishSettings()
    limit = settings.max_bytes
    try:
        async with asyncio.timeout(settings.upload_seconds):
            if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
                async with publish_upload.multipart(request, limit) as (file, body):
                    prepared = await asyncio.to_thread(publish_service.prepare, file)
                    async with registry(request).connection(nb) as conn, transaction(conn):
                        result = await publish_service.put(
                            conn,
                            token,
                            doc_key,
                            body,
                            file,
                            "file",
                            prepared,
                            fence=fence,
                        )
            else:
                if (
                    request.headers.get("content-type", "").split(";")[0].strip()
                    != "application/json"
                ):
                    raise ValueError("Expected JSON or multipart")
                raw = bytearray()
                async for block in request.stream():
                    raw.extend(block)
                    if len(raw) > limit + 65536:
                        raise APIError(
                            413, "input_too_large", "Publisher input exceeds the byte limit"
                        )
                text_body = TextDeclaration.model_validate_json(raw)
                data = text_body.text.encode()
                if len(data) > limit:
                    raise APIError(413, "input_too_large", "Publisher input exceeds the byte limit")
                text_size = await asyncio.to_thread(lambda: len(normalize(text_body.text).encode()))
                if text_size > settings.text_bytes:
                    raise APIError(413, "input_too_large", "Publisher input exceeds the text limit")
                prepared = publish_service.prepare(data)
                async with registry(request).connection(nb) as conn, transaction(conn):
                    result = await publish_service.put(
                        conn, token, doc_key, text_body, data, "text", prepared, fence=fence
                    )
    except APIError as exc:
        async with registry(request).connection(nb) as conn, transaction(conn):
            await publish.rejected(
                conn, token, doc_key, exc.problem.code or "invalid_publish_request"
            )
        raise
    except (ValueError, UnicodeError):
        async with registry(request).connection(nb) as conn, transaction(conn):
            await publish.rejected(conn, token, doc_key, "invalid_publish_request")
        raise APIError(
            422, "invalid_publish_request", "Invalid publisher declaration or multipart body"
        ) from None
    except TimeoutError:
        async with registry(request).connection(nb) as conn, transaction(conn):
            await publish.rejected(conn, token, doc_key, "publish_timeout")
        raise APIError(
            408, "publish_timeout", "Publisher request exceeded its time limit"
        ) from None
    return reply(result)


@router.delete("/documents/{doc_key}", response_model=Receipt)
async def retract(
    request: Request,
    nb: str,
    doc_key: Key,
    token: Publisher,
    expected_version: Annotated[int, Query(ge=0, le=9999999999)],
    fence: Annotated[bool, Query()] = False,
) -> JSONResponse:
    async with registry(request).connection(nb) as conn, transaction(conn):
        current = await publish.lock(conn, token, doc_key)
        result = await publish.retract(conn, current, expected_version, fence=fence)
    return reply(result)


@router.get("/documents", response_model=Page[DocumentStatus])
async def documents(
    request: Request,
    nb: str,
    token: Publisher,
    limit: Limit = 100,
    cursor: Cursor = None,
) -> JSONResponse:
    async with registry(request).connection(nb) as conn:
        result = await publish.list_documents(conn, token.producer_id, limit=limit, cursor=cursor)
    return JSONResponse(result.model_dump(), headers={"Cache-Control": "no-store"})


@router.get("/documents/{doc_key}", response_model=CurrentStatus)
async def document(request: Request, nb: str, doc_key: Key, token: Publisher) -> JSONResponse:
    async with registry(request).connection(nb) as conn:
        result = await publish.status(conn, token.producer_id, doc_key=doc_key)
    return JSONResponse(result.model_dump(), headers={"Cache-Control": "no-store"})


@router.get("/receipts/{receipt}", response_model=Status)
async def receipt_status(
    request: Request, nb: str, receipt: ReceiptID, token: Publisher
) -> JSONResponse:
    async with registry(request).connection(nb) as conn:
        result = await publish.status(conn, token.producer_id, receipt=receipt)
    return JSONResponse(result.model_dump(), headers={"Cache-Control": "no-store"})


@router.get("/producer", response_model=ProducerInfo)
async def producer_self(request: Request, nb: str, token: Publisher) -> JSONResponse:
    async with registry(request).connection(nb) as conn:
        result = await publish.producer_info(conn, token.producer_id)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
