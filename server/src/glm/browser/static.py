"""Static SPA delivery, with reserved service prefixes and traversal protection."""

import base64
import hashlib
import re
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from glm.api.errors import APIError
from glm.pages.script_hash import SCRIPT_HASH

CSP = (
    f"default-src 'none'; script-src 'self' '{SCRIPT_HASH}'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; media-src 'self'; "
    "worker-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def install(app: FastAPI, dist: Path) -> None:
    root = dist.expanduser().resolve()

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def application(request: Request, path: str) -> Response:
        if path.split("/", 1)[0] in {"api", "ctx", "dav", "mcp"}:
            raise APIError(404, "not_found", "Unknown service endpoint")
        headers = {
            "Content-Security-Policy": CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "Cache-Control": "no-store",
        }
        try:
            candidate = (root / path).resolve()
        except RuntimeError as exc:
            if path != "index.html":
                raise APIError(404, "not_found", "Unknown application path") from exc
            candidate = root / "index.html"
        if not candidate.is_relative_to(root):
            raise APIError(404, "not_found", "Unknown application path")
        try:
            index = (root / "index.html").resolve()
        except RuntimeError:
            index = None
        fallback = not candidate.is_file() and not path.startswith("assets/")
        if (
            index is not None
            and index.is_relative_to(root)
            and index.is_file()
            and (candidate == index or fallback)
        ):
            # Hash the trusted deployed HTML and serve those same bytes. Copy edits,
            # alternate GLM_WEB_DIST builds and in-place rebuilds need no Python edit.
            html = index.read_text(encoding="utf-8")
            hashes = " ".join(
                "'sha256-"
                + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
                + "'"
                for script in re.findall(r"<script>([\s\S]*?)</script>", html)
            )
            if hashes:
                headers["Content-Security-Policy"] = CSP.replace(
                    "script-src 'self'", f"script-src 'self' {hashes}"
                )
            return HTMLResponse(html, headers=headers)
        if candidate.is_file():
            if candidate.parent.name == "assets" and re.search(r"-[\w-]{8,}\.", candidate.name):
                headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return FileResponse(candidate, headers=headers)
        if path.startswith("assets/"):
            raise APIError(404, "not_found", "Asset not found")
        return HTMLResponse(
            "<!doctype html><html lang=en><meta charset=utf-8><title>google-lm</title>"
            "<h1>google-lm</h1><p>Build the web application with <code>make web</code>, "
            "then restart <code>glm serve</code>. Set <code>GLM_WEB_DIST</code> to the "
            "build directory if it is installed separately.</p></html>",
            headers=headers,
        )
