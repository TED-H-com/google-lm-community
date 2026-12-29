"""Bearer-only Markdown preview of approved project notes."""

import html
import logging
import re
from contextlib import aclosing
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from glm.api.errors import APIError, DatabaseSessionLimit, response
from glm.api.usage import record_usage
from glm.auth.grants import db_identity
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import now
from glm.mcp.auth import InsufficientScope, Survey, survey
from glm.mcp.reads import traceparent
from glm.mcp.settings import MCPSettings
from glm.store import ctx, read_audit

prefix = ""
router = APIRouter()


class _PreviewSwitch(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    ctx_preview: bool = False


class CtxSettings(_PreviewSwitch):
    ctx_max_bytes: int = Field(default=32768, ge=4096, le=65536)


_HEADERS = {
    "Cache-Control": "private, no-store",
    "Vary": "Authorization",
    "X-Content-Type-Options": "nosniff",
}


def _markdown(body: str | bytes = "# Not found\n", status: int = 404) -> Response:
    return Response(body, status_code=status, media_type="text/markdown", headers=_HEADERS)


class ContextPreviewGate:
    """Reject disabled or malformed requests before PublisherGate examines Authorization."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = get_route_path(scope)
        if path != "/ctx" and not path.startswith("/ctx/"):
            return await self.app(scope, receive, send)

        async def head(message: Message) -> None:
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        respond = head if scope["method"] == "HEAD" else send
        if not _PreviewSwitch().ctx_preview:
            return await _markdown()(scope, receive, respond)
        if scope.get("query_string") or b"?" in scope.get("raw_path", b""):
            error = APIError(400, "query_not_allowed", "Query strings are not allowed")
            result = response(error.problem)
            result.headers.update(_HEADERS)
            return await result(scope, receive, respond)
        if scope["method"] not in {"GET", "HEAD"} or not re.fullmatch(
            r"/ctx/[a-z0-9][a-z0-9-]{0,62}\.md", path
        ):
            return await _markdown()(scope, receive, respond)
        scope.setdefault("state", {})["ctx_max_bytes"] = CtxSettings().ctx_max_bytes
        await self.app(scope, receive, respond)


def _inline(text: str) -> str:
    text = re.sub(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    line = html.escape(" ".join(text.split()), quote=False)
    line = re.sub(r"([\\`*_\[\]{}()#!|~:@])", r"\\\1", line)
    return re.sub(r"(?i)\b(www)\.", r"\1\\.", line)


def _item(slug: str, note: ctx.Note) -> str:
    uri = f"glm://{quote(slug, safe='')}/sources/{note.source_id}?version={note.version}"
    return (
        f"- [{_inline(note.title)}]({uri}): {_inline(note.summary)} "
        f"(doc_key `{note.doc_key}`, version {note.version}, sha256 `{note.digest[:16]}`, "
        f"updated {note.updated})\n"
    )


async def _audit(
    request: Request, found: Survey, matched: set[str], items: list[tuple[str, str, bytes]]
) -> bool:
    registry: DatabaseRegistry = request.app.state.registry
    entries = await registry.entries() if len(found.access) > 1 else {}
    # Aliases for the same database share one row, as on MCP.
    targets: dict[tuple[str, str], str] = {}
    names = {
        slug: targets.setdefault(db_identity(slug, entries.get(slug)), slug)
        for slug in found.access
    }
    ids: dict[str, list[str]] = {slug: [] for slug in targets.values()}
    for slug, source_id, _ in items:
        ids[names[slug]].append(source_id)
    visible = {names[slug] for slug in matched}
    trace = traceparent(request.headers.get("traceparent"))
    days = MCPSettings().read_audit_days
    success = True
    for slug, source_ids in ids.items():
        try:
            async with registry.connection(slug) as conn, transaction(conn):
                await read_audit.append(
                    conn,
                    token=found.access[slug].token,
                    surface="ctx",
                    operation="ctx",
                    source_ids=source_ids,
                    outcome="ok" if slug in visible else "not_found",
                    client=None,
                    protocol_version=None,
                    traceparent=trace,
                    days=days,
                )
        except Exception as exc:
            logging.getLogger(__name__).error("Context read audit failed (%s)", type(exc).__name__)
            success = False
    return success


@router.api_route("/ctx/{project}.md", methods=["GET", "HEAD"], include_in_schema=False)
async def context(request: Request, project: str) -> Response:
    limit: int = request.state.ctx_max_bytes
    try:
        found = await survey(request, scopes=("read",), allow_auth_disabled=False)
    except (InsufficientScope, DatabaseSessionLimit):
        return _markdown()

    registry: DatabaseRegistry = request.app.state.registry
    generated = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    header = (
        f"# {project}\n\n"
        f"> Approved, curated context from google-lm. Read-only. Generated {generated}. "
        "Cite by source and version.\n"
    ).encode()
    footer = f"\n> Unchecked notebooks: {found.unchecked}\n".encode() if found.unchecked else b""
    remaining = limit - len(header) - len(footer)
    items: list[tuple[str, str, bytes]] = []
    matched: set[str] = set()
    total = 0
    for slug, access in sorted(found.access.items()):
        if access.token is not None:
            record_usage(request, slug, access.token)
        async with registry.connection(slug) as conn:
            if total > len(items):
                if count := await ctx.count(conn, project):
                    matched.add(slug)
                    total += count
                continue
            heading = f"\n## {_inline(slug)}\n\n"
            async with aclosing(ctx.notes(conn, project)) as notes:
                async for count, note in notes:
                    if heading:
                        matched.add(slug)
                        total += count
                    item = (heading + _item(slug, note)).encode()
                    if len(item) > remaining:
                        break
                    items.append((slug, note.source_id, item))
                    remaining -= len(item)
                    heading = ""

    # Keep headings with their first items. Only reclaim space for a marker if needed.
    while total > len(items):
        marker = f"- … {total - len(items)} more; use MCP search.\n".encode()
        if len(marker) <= remaining:
            footer += marker
            break
        remaining += len(items.pop()[2])
    with anyio.CancelScope(shield=True):
        if not await _audit(request, found, matched, items):
            return _markdown("# Temporarily unavailable\n", 503)
    if not total:
        return _markdown()
    return _markdown(header + b"".join(item for _, _, item in items) + footer, 200)
