"""Best-effort last-used telemetry, scheduled only after the HTTP response body is sent."""

import asyncio
import logging
from collections import OrderedDict
from datetime import timedelta

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import AccessToken, now
from glm.store import tokens

logger = logging.getLogger(__name__)


def record_usage(request: Request, slug: str, token: AccessToken) -> None:
    """Record a used notebook grant in the bounded per-request usage map."""
    current = getattr(request.state, "token_usage", None)
    if isinstance(current, tuple) and len(current) == 2:
        prev_slug, prev_token = current
        current = {(prev_slug, prev_token.id): (prev_slug, prev_token)}
        request.state.token_usage = current
    elif not isinstance(current, dict):
        current = {}
        request.state.token_usage = current
    key = (slug, token.id)
    if len(current) < 256 or key in current:
        current[key] = (slug, token)


class TokenUsageRecorder:
    """One bounded background writer per API process; never an auth dependency write."""

    def __init__(self, registry: DatabaseRegistry) -> None:
        self.registry = registry
        self.pending: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.task: asyncio.Task[None] | None = None
        self.closed = False

    def record(self, slug: str, token: AccessToken) -> None:
        if self.closed or (
            token.last_used_at and token.last_used_at >= now() - timedelta(minutes=1)
        ):
            return
        key = (slug, token.id)
        if len(self.pending) >= 1024 and key not in self.pending:
            return  # Telemetry is best effort; authentication already succeeded.
        self.pending[key] = None
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._flush(), name="glm-token-usage")
            self.registry.track_background(self.task)

    async def _flush(self) -> None:
        while self.pending:
            (slug, token_id), _ = self.pending.popitem(last=False)
            try:
                async with self.registry.connection(slug) as conn, transaction(conn):
                    # A token being revoked or a slow database must not monopolize this writer.
                    conn.call_timeout = min(conn.call_timeout, 1000)
                    await tokens.touch(conn, token_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "Could not update last-used telemetry for %s (%s)", slug, type(exc).__name__
                )

    async def drain(self) -> None:
        if self.task:
            await self.task

    async def close(self) -> None:
        self.closed = True
        if self.task:
            try:
                await asyncio.wait_for(
                    self.task, min(2, self.registry.settings.shutdown_grace_seconds)
                )
            except (TimeoutError, asyncio.CancelledError):
                pass
        self.pending.clear()


class UsageMiddleware:
    def __init__(self, app: ASGIApp, recorder: TokenUsageRecorder) -> None:
        self.app, self.recorder = app, recorder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def sent(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                usage = scope.get("state", {}).get("token_usage")
                if isinstance(usage, dict):
                    for slug, token in usage.values():
                        self.recorder.record(slug, token)
                elif isinstance(usage, tuple) and len(usage) == 2:
                    self.recorder.record(*usage)

        await self.app(scope, receive, sent)
        # The writer starts only after the body is sent. Give it one turn now so its
        # connection opens for this request, not during a later failed-authentication delay.
        task = self.recorder.task
        if task is not None and not task.done():
            await asyncio.sleep(0)
