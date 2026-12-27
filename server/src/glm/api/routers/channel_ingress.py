"""Authenticated platform ingress outside /api/v1. Raw bytes are authenticated before parsing."""

import base64
import hashlib
import hmac
import json
import math
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask

from glm.api.deps import registry
from glm.api.errors import APIError
from glm.api.sse import Event, stream
from glm.channels.service import Runtime, runtime
from glm.channels.text import say
from glm.channels.types import NotebookUnavailableError
from glm.store import channels as store
from glm.store import jobs

prefix = "/channels"
router = APIRouter()


async def body_bytes(request: Request) -> bytes:
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > 1024 * 1024:
            raise APIError(413, "channel_body_too_large", "Webhook body exceeds 1 MiB")
    return bytes(data)


def authenticate(service: Runtime, account: str, channel: str, body: bytes, headers: Any) -> None:
    configured = service.account(account)
    if configured.channel != channel:
        raise APIError(404, "channel_not_found", "Account is not configured for this channel")
    secret = configured.secret.get_secret_value().encode()
    if not secret:
        raise APIError(401, "channel_unauthorized", "A webhook secret is required")
    valid = False
    if channel == "telegram":
        valid = hmac.compare_digest(
            headers.get("x-telegram-bot-api-secret-token", "").encode(), secret
        )
    elif channel == "line":
        expected = base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest())
        valid = hmac.compare_digest(headers.get("x-line-signature", "").encode(), expected)
    else:
        bearer = headers.get("authorization", "")
        valid = hmac.compare_digest(bearer.encode(), b"Bearer " + secret)
        if not valid:
            stamp = headers.get("x-glm-timestamp", "")
            try:
                fresh = abs(time.time() - int(stamp)) <= 300
            except ValueError:
                fresh = False
            expected = (
                "sha256="
                + hmac.new(secret, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
            )
            valid = fresh and hmac.compare_digest(
                headers.get("x-glm-signature", "").encode(), expected.encode()
            )
    if not valid:
        raise APIError(401, "channel_unauthorized", "Webhook authentication failed")


def public(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record[key] for key in ("id", "state", "response") if key in record}


async def updates(service: Runtime, record: dict[str, Any]) -> AsyncIterator[Event]:
    yield Event("accepted", public(record))
    if record.get("state") in {
        "completed",
        "unpaired",
        "ignored",
        "unavailable",
        "throttled",
        "unconfirmed",
    }:
        yield Event("completed", public(record))
        return
    import asyncio

    deadline = time.monotonic() + service.settings.channel_sync_timeout
    last = ""
    while time.monotonic() < deadline:
        async with service.registry.connection(record["notebook"]) as conn:
            current = await store.inbox(conn, record["id"])
            job = await jobs.get(conn, current["job_id"])
        output = current["response"]
        encoded = json.dumps(output, sort_keys=True)
        if encoded != last:
            yield Event("response", {"id": current["id"], "response": output})
            last = encoded
        if current["state"] == "completed" or job and job.state in {"failed", "cancelled"}:
            if job and job.state in {"failed", "cancelled"}:
                current["state"] = job.state
            yield Event("completed", public(current))
            return
        await asyncio.sleep(0.2)
    yield Event("pending", {"id": record["id"], "state": "queued"})


@router.post("/{channel}/{account}", response_model=dict[str, Any])
async def ingress(channel: str, account: str, request: Request) -> JSONResponse | StreamingResponse:
    service = runtime(registry(request))
    body = await body_bytes(request)
    authenticate(service, account, channel, body, request.headers)
    try:
        payload = json.loads(body)
        events = service.adapter(account).receive(payload)
    except (ValueError, KeyError, TypeError, AttributeError, ValidationError):
        raise APIError(422, "invalid_channel_event", "Invalid or oversized channel event") from None

    try:
        results = await service.submit_batch(account, events, wait=False, acknowledge=False)
    except NotebookUnavailableError as exc:
        error = APIError(
            503,
            "channel_notebooks_unavailable",
            say("retry_webhook", exc.language or (events[0].language if events else "en")),
        )
        error.headers["Retry-After"] = str(max(30, math.ceil(exc.retry_after)))
        raise error from None

    def acknowledged(
        response: JSONResponse | StreamingResponse,
    ) -> JSONResponse | StreamingResponse:
        # Runs after a successful response send; cancellation/errors retain the outcomes.
        response.background = BackgroundTask(service.acknowledge_batch, account, events, results)
        return response

    if channel == "webhook" and results:
        record = results[0]
        if "text/event-stream" in request.headers.get("accept", ""):
            return acknowledged(stream(request, updates(service, record)))
        if request.query_params.get("wait", "true") == "true":
            async for item in updates(service, record):
                if item.name == "completed":
                    return acknowledged(JSONResponse(item.data))
            return acknowledged(JSONResponse(public(record), status_code=202))
        return acknowledged(JSONResponse(public(record), status_code=202))
    return acknowledged(JSONResponse({"ok": True, "items": [public(item) for item in results]}))
