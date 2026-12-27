"""Bound concurrent delays for failed owner authentication, without locking out the owner."""

import asyncio

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from glm.api.errors import APIError, response
from glm.auth.owner import matches_owner_authorization
from glm.db.registry import DatabaseRegistry

DELAY_SECONDS = 0.5
MAX_DELAYED_ATTEMPTS = 4


def mark_attempt(request: Request, *, restricted: bool = False) -> None:
    request.state.glm_auth_attempt = True
    if restricted:
        request.state.glm_auth_restricted = True


class FailedAuthenticationDelay:
    def __init__(self, app: ASGIApp, registry: DatabaseRegistry) -> None:
        self.app = app
        self.registry = registry
        self.delayed = 0

    def is_owner(self, scope: Scope) -> bool:
        settings = self.registry.settings
        if settings.auth_disabled:
            return True
        headers = [v for k, v in scope.get("headers", []) if k.lower() == b"authorization"]
        return len(headers) == 1 and matches_owner_authorization(settings.owner_token, headers[0])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # ProxyMiddleware copies the scope; share its request state with that copy.
        scope.setdefault("state", {})
        replaced = False

        async def delayed_send(message: Message) -> None:
            nonlocal replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                state = scope.get("state", {})
                failed = state.get("glm_auth_attempt") and (
                    message["status"] == 401
                    or message["status"] == 403
                    and state.get("glm_auth_restricted")
                )
                if failed and not self.is_owner(scope):
                    if self.delayed >= MAX_DELAYED_ATTEMPTS:
                        replaced = True
                        problem = APIError(
                            429,
                            "authentication_throttled",
                            "Too many failed authentication attempts; try again shortly / "
                            "身分驗證失敗次數過多，請稍後再試",
                        )
                        result = response(problem.problem)
                        result.headers["Retry-After"] = "1"
                        result.headers["Cache-Control"] = "no-store"
                        await result(scope, receive, send)
                        return
                    self.delayed += 1
                    try:
                        await asyncio.sleep(DELAY_SECONDS)
                    finally:
                        self.delayed -= 1
            await send(message)

        await self.app(scope, receive, delayed_send)
