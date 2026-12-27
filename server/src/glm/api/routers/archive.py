"""Archive endpoints (owner only): download an archive, restore one, follow a restore.

Also exports ``middleware``: requests for a notebook whose restore is incomplete get a
``409 restore_incomplete`` problem saying so, instead of a generic "not initialized".
The check only touches the database when the notebook is already not ready.
"""

import asyncio
import logging
import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from time import monotonic
from typing import Annotated, Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import StreamingResponse
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from glm.api.deps import Owner, bearer, owner_actor, registry
from glm.api.errors import ERROR_RESPONSES, APIError, DatabaseSessionLimit
from glm.api.sse import Event, stream
from glm.archive.backup import backup_name
from glm.archive.crypto import normalize
from glm.archive.errors import ArchiveError, PassphraseTooShort
from glm.archive.export import _check_source, export_stream
from glm.archive.fence import operation
from glm.archive.restore import compatible, target_state, verify_file
from glm.archive.runs import TERMINAL, RestoreRuns, status_from_mark
from glm.archive.settings import ArchiveSettings
from glm.archive.spool import write as write_spool
from glm.asyncio_tools import protected
from glm.browser.session import require_browser_header
from glm.db.registry import DatabaseRegistry, MissingNotebookConfiguration
from glm.db.sql import public_database_error, session_limit
from glm.store import archive as store

router = APIRouter(prefix="/notebooks/{nb}/archive", tags=["archive"], responses=ERROR_RESPONSES)
PASSPHRASE_HEADER = "X-Archive-Passphrase"
Passphrase = Annotated[str | None, Header(alias=PASSPHRASE_HEADER)]


def _runs(request: Request) -> RestoreRuns:
    state = request.app.state
    if not hasattr(state, "archive_restores"):
        spool = registry(request).settings.spool_dir.expanduser()
        state.archive_restores = RestoreRuns(spool)
    return state.archive_restores


def _problem(exc: ArchiveError) -> APIError:
    if exc.__cause__ is not None or (exc.__context__ is not None and not exc.__suppress_context__):
        logging.getLogger(__name__).warning("Archive operation failed", exc_info=exc)
        return APIError(
            exc.status,
            exc.code,
            "The archive operation failed; check the server log. "
            "/ 封存作業失敗，請查看伺服器日誌。",
        )
    return APIError(exc.status, exc.code, exc.detail)


async def _known(request: Request, nb: str) -> DatabaseRegistry:
    reg = registry(request)
    if nb not in await reg.entries():
        raise APIError(404, "notebook_not_found", f"Unknown notebook: {nb}")
    return reg


def _decode_passphrase_header(raw: str) -> str:
    if any(ord(ch) > 0x7F for ch in raw):
        try:
            raw = raw.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
    if "%" in raw:
        try:
            return unquote(raw, errors="strict")
        except UnicodeDecodeError:
            return raw
    return raw


def _passphrase(value: str | None) -> str | None:
    if value is None:
        return None
    decoded = _decode_passphrase_header(value)
    try:
        normalize(decoded)
    except PassphraseTooShort as exc:
        raise _problem(exc) from exc
    return decoded


@router.get(
    "",
    response_class=StreamingResponse,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def download(
    request: Request,
    nb: str,
    actor: Owner,
    passphrase: Passphrase = None,
    without_credentials: Annotated[bool, Query()] = False,
) -> StreamingResponse:
    """Stream a consistent archive of the notebook, produced on the fly (nothing kept)."""
    if "authorization" not in request.headers:
        require_browser_header(request)
    reg = await _known(request, nb)
    secret = _passphrase(passphrase)
    if secret is None and "without_credentials" in request.query_params and not without_credentials:
        raise APIError(
            422,
            "plain_credentials_refused",
            "Credentials are included in a download only when a passphrase is supplied.",
        )
    effective_without = True if secret is None else without_credentials
    settings = ArchiveSettings()
    try:
        async with store.session(reg, nb, call_timeout=60) as conn:
            await _check_source(conn, None)
    except ArchiveError as exc:
        raise _problem(exc) from exc
    except MissingNotebookConfiguration:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Archive could not be opened: %s", exc)
        if session_limit(exc):
            raise DatabaseSessionLimit() from exc
        raise APIError(503, "database_unreachable", public_database_error(exc)) from exc

    async def body() -> AsyncIterator[bytes]:
        async for data in export_stream(
            reg,
            nb,
            without_credentials=effective_without,
            passphrase=secret,
            actor=actor,
            settings=settings,
        ):
            yield data

    filename = backup_name(nb)
    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"; '
            f"filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _spool_bytes(spool: Path) -> int:
    spool.mkdir(parents=True, exist_ok=True, mode=0o700)
    return sum(p.stat().st_size for p in spool.iterdir() if p.is_file())


async def _state(reg: DatabaseRegistry, nb: str) -> dict[str, Any]:
    try:
        async with store.session(reg, nb, call_timeout=60) as conn:
            return await target_state(conn)
    except MissingNotebookConfiguration:
        raise
    except Exception as exc:
        if session_limit(exc):
            raise DatabaseSessionLimit() from exc
        logging.getLogger(__name__).warning("Archive status unavailable", exc_info=exc)
        return {
            "state": "unreachable",
            "mark": None,
            "empty": None,
            "content": [],
            "error": public_database_error(exc),
        }


@router.get("/restore")
async def restore_state(request: Request, nb: str, actor: Owner) -> dict[str, Any]:
    """Can this notebook take a restore, and the running/last/incomplete restore if any."""
    reg = await _known(request, nb)
    state = await _state(reg, nb)
    run = _runs(request).get(nb)
    mark = state.pop("mark", None)
    restore = run.status() if run else None
    if mark is not None and (run is None or run.state in TERMINAL):
        if run is None or run.state != "succeeded":
            restore = status_from_mark(mark, ArchiveSettings())
    return {
        "notebook": {
            "slug": nb,
            "state": state["state"],
            "empty": state.get("empty"),
            "content": state.get("content", []),
        },
        "restore": restore,
    }


@router.post("/restore", status_code=202)
async def start_restore(
    request: Request,
    nb: str,
    actor: Owner,
    passphrase: Passphrase = None,
    with_credentials: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Upload an archive (raw body) into this empty, prepared notebook and start restoring it."""
    if "authorization" not in request.headers:
        require_browser_header(request)
    reg = await _known(request, nb)
    runs = _runs(request)
    if runs.running(nb):
        raise APIError(409, "restore_running", "A restore into this notebook is already running")
    settings = ArchiveSettings()
    secret = _passphrase(passphrase)
    spool = reg.settings.spool_dir.expanduser()
    await asyncio.to_thread(runs.sweep, spool)
    await asyncio.to_thread(spool.mkdir, parents=True, exist_ok=True, mode=0o700)
    path = spool / f"restore-{nb}-{os.getpid()}-{secrets.token_hex(8)}.glma"
    runs.active_files.add(path)
    keep = False
    try:
        size = 0
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            async for part in request.stream():
                size += len(part)
                if size > settings.max_upload_bytes:
                    raise APIError(
                        413,
                        "archive_too_large",
                        f"The archive exceeds the {settings.max_upload_bytes} byte upload "
                        "or spool limit; restore it on the server with glm archive import.",
                    )
                try:
                    await protected(
                        asyncio.to_thread(write_spool, spool, file, part, settings.max_spool_bytes)
                    )
                except ArchiveError as exc:
                    raise _problem(exc) from exc
        if size == 0:
            raise APIError(
                422, "archive_unsupported", "The upload is empty; choose an archive file"
            )
        try:
            archive = await protected(
                asyncio.to_thread(lambda: verify_file(path, secret, settings=settings))
            )
            compatible(archive)
        except ArchiveError as exc:
            raise _problem(exc) from exc
        async with runs.lock(nb):
            if runs.running(nb):
                raise APIError(
                    409, "restore_running", "A restore into this notebook is already running"
                )
            state = await _state(reg, nb)
            mark = state.get("mark")
            if state["state"] == "restoring" and mark is not None:
                if status_from_mark(mark, settings)["state"] == "running":
                    raise APIError(
                        409, "restore_running", "A restore into this notebook is running"
                    )
            elif state["state"] != "ready":
                raise APIError(
                    409,
                    "notebook_not_prepared",
                    f"Notebook {nb} is {state['state']}: prepare it with glm db bootstrap and "
                    "glm db init before restoring into it.",
                )
            elif not state["empty"]:
                listed = ", ".join(f"{c['table']} ({c['rows']})" for c in state["content"])
                raise APIError(
                    409,
                    "notebook_not_empty",
                    f"Restoring needs an empty notebook; {nb} holds content ({listed}). Prepare a "
                    "new notebook and restore into it, or replace this one on the server with "
                    f"glm archive import FILE --into {nb} --replace.",
                )
            summary = {
                "notebook_title": archive.get("notebook", {}).get("title"),
                "notebook_id": archive.get("notebook", {}).get("id"),
                "created_at": archive.get("created_at"),
                "without_credentials": not with_credentials,
                "encrypted": bool(archive.get("encrypted")),
                "bytes": size,
            }
            run = runs.start(
                reg,
                nb,
                path,
                passphrase=secret,
                with_credentials=with_credentials,
                archive=archive,
                summary=summary,
                actor=actor,
                settings=settings,
            )
            keep = True
            return run.status()
    finally:
        if not keep:
            runs.active_files.discard(path)
            path.unlink(missing_ok=True)


@router.get("/restore/events")
async def restore_events(request: Request, nb: str, actor: Owner) -> StreamingResponse:
    """SSE: ``status`` first, ``progress`` while running, then ``done`` or ``failed``."""
    reg = await _known(request, nb)
    run = _runs(request).get(nb)
    state = await _state(reg, nb) if run is None else None

    async def events() -> AsyncIterator[Event]:
        if run is None:
            assert state is not None
            mark = state.get("mark")
            payload = status_from_mark(mark, ArchiveSettings()) if mark else {"restore": None}
            yield Event("status", payload)
            return
        yield Event("status", run.status())
        seen = run.version
        while run.state not in TERMINAL:
            run.changed.clear()
            if run.version == seen:
                try:
                    await asyncio.wait_for(run.changed.wait(), 10)
                except TimeoutError:
                    pass
            if run.version != seen and run.state not in TERMINAL:
                seen = run.version
                yield Event("progress", run.status())
                await asyncio.sleep(0.25)
        yield Event("done" if run.state == "succeeded" else "failed", run.status())

    return stream(request, events())


class ArchiveGate:
    """Say "restore incomplete" for a notebook whose restore did not finish (owner only)."""

    def __init__(self, app: ASGIApp, registry: DatabaseRegistry) -> None:
        self.app, self.registry = app, registry
        self._no_mark_cache: dict[str, tuple[str, float]] = {}

    def _notebook(self, path: str) -> str | None:
        parts = path.split("/")
        if parts[1:4] == ["api", "v1", "notebooks"] and len(parts) > 5 and parts[4]:
            return None if parts[5] in ("archive", "publish") else parts[4]
        # DAV never accepts REST owner credentials. Its own readiness check
        # enforces the restore fence after notebook authentication and scope.
        return None

    async def _is_owner(self, scope: Scope) -> bool:
        try:
            req = Request(scope)
            return owner_actor(req, await bearer(req)) is not None
        except Exception:
            return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with operation():
            await self._call(scope, receive, send)

    async def _call(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            nb = self._notebook(scope.get("path", ""))
            if nb is not None and await self._is_owner(scope):
                detail = await self._incomplete(nb)
                if detail is not None:
                    problem = {
                        "type": "about:blank",
                        "title": "Restore incomplete",
                        "status": 409,
                        "code": "restore_incomplete",
                        "detail": detail,
                    }
                    response = JSONResponse(
                        problem, status_code=409, media_type="application/problem+json"
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)

    async def _incomplete(self, nb: str) -> str | None:
        try:
            info = await self.registry.probe(nb)
            if info.state not in ("uninitialized", "needs_migration"):
                return None
            now = monotonic()
            cached = self._no_mark_cache.get(nb)
            if cached is not None and cached[0] == info.state and now < cached[1]:
                return None
            async with store.session(self.registry, nb, call_timeout=15) as conn:
                mark = await store.restore_mark(conn)
        except Exception:
            return None
        if mark is None:
            self._no_mark_cache[nb] = (
                info.state,
                monotonic() + min(2, self.registry.settings.readiness_ttl),
            )
            return None
        self._no_mark_cache.pop(nb, None)
        title = (mark.get("archive") or {}).get("notebook_title") or "an archive"
        if mark["state"] == "restoring":
            return (
                f"Notebook {nb} is being restored from {title} (phase {mark.get('phase')}). "
                "If no restore is running, run it again with the same archive to start over."
            )
        return (
            f"The restore of {title} into notebook {nb} did not finish; the notebook is "
            "incomplete and is not served. Run the restore again with the same archive "
            "(Settings › Backup and move, or glm archive import) to start over."
        )


middleware = ArchiveGate
__all__ = ["middleware", "router"]
