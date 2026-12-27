"""OpenAI errors and SSE framing are isolated from REST problem+json handlers."""

import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import oracledb
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from glm.answer.types import Message
from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.problems import public_problem
from glm.api.routers.answers import service
from glm.api.usage import record_usage
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import SESSION_LIMIT_MESSAGE, public_database_error, session_limit, transaction
from glm.dto import new_id
from glm.llm.base import ModelError
from glm.mcp.auth import InsufficientScope, NotebookUnavailable, survey
from glm.mcp.settings import MCPSettings
from glm.openai_compat.models import CompletionRequest
from glm.openai_compat.service import (
    CitationStream,
    generate,
    public_message,
    split_messages,
    usage,
    utility,
)
from glm.store import audit, chat
from glm.store import mcp as store

prefix = "/v1"
router = APIRouter()


def error(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "message": message,
                "type": "invalid_request_error" if status < 500 else "server_error",
                "param": None,
                "code": code,
            }
        },
        status,
        headers={**({"WWW-Authenticate": "Bearer"} if status == 401 else {}), **(headers or {})},
    )


def failure(exc: Exception) -> JSONResponse:
    logging.getLogger(__name__).warning("OpenAI-compatible request failed", exc_info=exc)
    if isinstance(exc, ClientDisconnect):
        return error(499, "client_closed_request", "The client closed the request")
    if isinstance(exc, MissingNotebookConfiguration):
        return error(
            503,
            "notebook_configuration_unavailable",
            "Notebook configuration is unavailable / 筆記本設定無法使用",
        )
    if isinstance(exc, NotebookUnavailable):
        return error(503, exc.problem.code, exc.problem.detail, exc.headers)
    if isinstance(exc, DatabaseSessionLimit):
        return error(exc.problem.status, exc.problem.code, exc.problem.detail, exc.headers)
    if isinstance(exc, APIError):
        return error(exc.problem.status, exc.problem.code, exc.problem.detail)
    if isinstance(exc, ModelError):
        problem = public_problem(exc)
        return error(problem.status, problem.code, problem.detail)
    if isinstance(exc, chat.ThreadBusyError):
        return error(409, "thread_busy", "The thread is busy / 對話執行緒忙碌中")
    if isinstance(exc, KeyError):
        return error(404, "not_found", "Unknown model or thread")
    if isinstance(exc, (ValidationError, ValueError)):
        return error(400, "invalid_request", "Invalid chat request / 聊天請求無效")
    if isinstance(exc, (oracledb.Error, TimeoutError)):
        capacity = session_limit(exc)
        return error(
            503,
            "temporarily_unavailable",
            f"{SESSION_LIMIT_MESSAGE}; {public_database_error(exc)}"
            if capacity
            else public_database_error(exc)
            if isinstance(exc, oracledb.Error)
            else "Notebook or model is temporarily unavailable",
            {"Retry-After": "30"} if capacity else None,
        )
    return error(500, "internal_error", "The completion could not be generated")


def answer_failure(data: dict[str, Any]) -> JSONResponse:
    """An `error` event of the answer service."""
    code, detail = str(data.get("code")), str(data.get("detail"))
    return error(500 if code == "answer_failed" else 503, code, detail)


@router.get("/models", response_model=None)
async def models(request: Request) -> Response:
    """Ready notebooks and their `slug:profile` variants, plus notebooks the caller may see
    that are not ready now, marked `glm_available: false` with the state and the reason."""
    try:
        found = await survey(request, scopes=("read",))
        profiles = await service(request).profiles.listing()
        data = []
        for slug, acc in sorted(found.verified.items()):
            if acc.token is not None:
                record_usage(request, slug, acc.token)
            if slug in found.access:
                for name in [slug, *(f"{slug}:{p.name}" for p in profiles.items)]:
                    data.append(
                        {
                            "id": name,
                            "object": "model",
                            "created": 0,
                            "owned_by": "google-lm",
                            "glm_available": True,
                        }
                    )
            else:
                notice = found.unavailable[slug]
                data.append(
                    {
                        "id": slug,
                        "object": "model",
                        "created": 0,
                        "owned_by": "google-lm",
                        "glm_available": False,
                        "glm_state": notice.state,
                        "glm_reason": notice.reason,
                    }
                )
        body: dict[str, Any] = {"object": "list", "data": data}
        if found.note():
            body["glm_notice"] = found.note()
        return JSONResponse(body)
    except InsufficientScope:
        # A verified token with no readable grants has an empty model list.
        return JSONResponse({"object": "list", "data": []})
    except Exception as exc:
        return failure(exc)


@router.post("/responses", response_model=None)
async def responses() -> Response:
    # Joplin explicitly retries chat/completions on 404 only.
    return error(404, "unsupported_endpoint", "Use /v1/chat/completions")


def frame(value: dict[str, Any]) -> str:
    return "data: " + json.dumps(value, ensure_ascii=False) + "\n\n"


@router.post("/chat/completions", response_model=None)
async def completions(request: Request) -> Response:
    try:
        raw = bytearray()
        authorization = request.headers.get("authorization", "")
        if not authorization.lower().startswith("bearer "):
            await survey(request)  # Credentials before anything about the body or a notebook.
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > MCPSettings().mcp_max_body_bytes:
                return error(413, "request_too_large", "Request body exceeds the configured limit")
        body = CompletionRequest.model_validate_json(raw)
        slug, _, profile = body.model.partition(":")
        need_write = not utility(body) and bool(body.user or request.headers.get("x-glm-thread"))
        required = ("read", "write") if need_write else ("read",)
        access = (await survey(request, slug, scopes=required)).access
        actor = access[slug]
        if actor.token is not None:
            record_usage(request, slug, actor.token)
        answers = service(request)
        listing = await answers.profiles.listing()
        if profile and profile not in {p.name for p in listing.items}:
            return error(404, "model_not_found", "Unknown model profile")
        question, _, _ = split_messages(body)
        thread_id = None
        if need_write:
            async with answers.registry.connection(slug) as conn, transaction(conn):
                thread_id = request.headers.get("x-glm-thread")
                if thread_id:
                    await store.claim_thread(conn, thread_id, actor.actor)
                else:
                    thread_id = await store.bind_thread(
                        conn, actor.actor, body.user or "", question
                    )
                    await audit.append(
                        conn,
                        actor.actor,
                        "openai.thread",
                        target_kind="thread",
                        target_id=thread_id,
                        detail={"token_name": actor.name, "client_name": "openai-compatible"},
                    )
        identifier = "chatcmpl-" + new_id()
        created = int(time.time())
        headers = {"X-GLM-Thread": thread_id} if thread_id else {}
        base = {"id": identifier, "created": created, "model": body.model}
        events = generate(answers, slug, body, actor, profile or None, thread_id)
        if body.stream:

            def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
                return frame(
                    {
                        **base,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                )

            async def frames() -> AsyncGenerator[str, None]:
                last_heartbeat = time.monotonic()
                text = CitationStream()
                try:
                    yield chunk({"role": "assistant", "content": ""})
                    async with aclosing(events) as stream:
                        async for event in stream:
                            if await request.is_disconnected():
                                return
                            if event is None:
                                if time.monotonic() - last_heartbeat >= 10:
                                    yield ": heartbeat\n\n"
                                    last_heartbeat = time.monotonic()
                                continue
                            if event.name == "retrieval":
                                text.passages = len(event.data["passages"])
                            elif event.name == "delta":
                                visible = text.feed(str(event.data["text"]))
                                if visible:
                                    yield chunk({"content": visible})
                                    last_heartbeat = time.monotonic()
                            elif event.name == "error":
                                yield (
                                    "data: "
                                    + bytes(answer_failure(event.data).body).decode()
                                    + "\n\n"
                                )
                            elif event.name == "message.completed":
                                message = Message.model_validate(event.data["message"])
                                projected = public_message(message, slug)
                                rest = text.rest(projected.pop("content"))
                                projected.pop("role")
                                for i in range(0, len(rest), 256):
                                    yield chunk({"content": rest[i : i + 256]})
                                yield chunk(projected, "stop")
                                if body.stream_options and body.stream_options.include_usage:
                                    yield frame(
                                        {
                                            **base,
                                            "object": "chat.completion.chunk",
                                            "choices": [],
                                            "usage": usage(message),
                                        }
                                    )
                    yield "data: [DONE]\n\n"
                except Exception as exc:
                    yield "data: " + bytes(failure(exc).body).decode() + "\n\ndata: [DONE]\n\n"

            return StreamingResponse(
                frames(),
                media_type="text/event-stream",
                headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        async with aclosing(events) as stream:
            async for event in stream:
                if await request.is_disconnected():
                    break
                if event is None:
                    continue
                if event.name == "error":
                    return answer_failure(event.data)
                if event.name == "message.completed":
                    message = Message.model_validate(event.data["message"])
                    return JSONResponse(
                        {
                            **base,
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": public_message(message, slug),
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": usage(message),
                        },
                        headers=headers,
                    )
        return Response(status_code=499)
    except Exception as exc:
        return failure(exc)


@router.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    include_in_schema=False,
)
async def unknown_endpoint(path: str) -> Response:
    # Keep the SPA's catch-all from turning an unknown API operation into HTML/200.
    return error(404, "unsupported_endpoint", "Unknown OpenAI-compatible endpoint")
