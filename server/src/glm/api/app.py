"""FastAPI application factory. Application lifespan owns and closes the registry."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import oracledb
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from glm.api.auth_delay import FailedAuthenticationDelay
from glm.api.errors import ERROR_RESPONSES, APIError, response
from glm.api.problems import public_problem
from glm.api.publisher_gate import PublisherGate
from glm.api.routers.ctx import ContextPreviewGate
from glm.api.usage import TokenUsageRecorder, UsageMiddleware
from glm.archive.errors import ArchiveError
from glm.asyncio_tools import protected
from glm.browser.session import SessionSigner
from glm.browser.settings import BrowserSettings
from glm.browser.static import install
from glm.config import Settings
from glm.db.registry import DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import session_limit
from glm.discovery import modules
from glm.dto import Problem
from glm.llm.base import ModelError
from glm.ops.proxy import ProxyMiddleware
from glm.store.chat import ThreadBusyError

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, registry: DatabaseRegistry | None = None
) -> FastAPI:
    reg = registry or DatabaseRegistry(settings or Settings())
    usage = TokenUsageRecorder(reg)

    async def shutdown() -> None:
        try:
            await usage.close()
        finally:
            await reg.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if reg.settings.auth_disabled:
            logger.warning("GLM_AUTH_DISABLED is enabled: local development only; bind to loopback")
        try:
            yield
        finally:
            await protected(shutdown())

    # The schema and the interactive documentation are not public: the owner reads the schema at
    # /api/v1/openapi.json (see glm.api.routers.core), and clients are generated from that.
    app = FastAPI(
        title="google-lm",
        version="1.2.0",
        lifespan=lifespan,
        responses=ERROR_RESPONSES,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.registry = reg
    browser_settings = BrowserSettings()
    owner_secret = reg.settings.owner_token
    app.state.browser_signer = SessionSigner(
        browser_settings, owner_secret.get_secret_value() if owner_secret is not None else None
    )
    app.state.token_usage = usage
    app.add_middleware(UsageMiddleware, recorder=usage)
    app.add_middleware(ProxyMiddleware)

    def _problem_response(request: Request, problem: Problem) -> JSONResponse:
        res = response(problem)
        if request.url.path.startswith(("/api/v1/agent-tokens", "/api/v1/me/", "/api/v1/search")):
            res.headers["Cache-Control"] = "no-store"
        return res

    @app.exception_handler(APIError)
    async def api_error(request: Request, exc: APIError) -> JSONResponse:
        result = _problem_response(request, public_problem(exc))
        result.headers.update(exc.headers)
        return result

    @app.exception_handler(ArchiveError)
    async def archive_error(request: Request, exc: ArchiveError) -> JSONResponse:
        return _problem_response(
            request,
            Problem(
                title=exc.code.replace("_", " ").capitalize(),
                status=exc.status,
                detail=exc.detail,
                code=exc.code,
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        detail = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        return _problem_response(
            request,
            Problem(title="Validation error", status=422, detail=detail, code="validation_error"),
        )

    @app.exception_handler(ValueError)
    @app.exception_handler(MissingNotebookConfiguration)
    @app.exception_handler(KeyError)
    @app.exception_handler(oracledb.Error)
    @app.exception_handler(ModelError)
    @app.exception_handler(ThreadBusyError)
    async def operation_error(request: Request, exc: Exception) -> JSONResponse:
        logger.warning("Request failed on %s %s", request.method, request.url.path, exc_info=exc)
        result = _problem_response(request, public_problem(exc))
        if isinstance(exc, oracledb.Error) and session_limit(exc):
            result.headers["Retry-After"] = "30"
        return result

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        result = _problem_response(
            request,
            Problem(
                title="HTTP error",
                status=exc.status_code,
                detail=str(exc.detail),
                code="http_error",
            ),
        )
        if exc.headers:
            result.headers.update(exc.headers)
        return result

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled request error")
        return _problem_response(request, public_problem(exc))

    for module in modules("glm.api.routers"):
        if hasattr(module, "router"):
            app.include_router(module.router, prefix=getattr(module, "prefix", "/api/v1"))
        if hasattr(module, "middleware"):
            app.add_middleware(module.middleware, registry=reg)
    install(app, browser_settings.web_dist)
    # The publisher boundary encloses extensions; the delay also covers its denials.
    app.add_middleware(PublisherGate, registry=reg)
    app.add_middleware(ContextPreviewGate)
    app.add_middleware(FailedAuthenticationDelay, registry=reg)
    return app
