"""DAV has its own plain-text failures: 404 must never mean an unavailable notebook."""

import base64
import binascii
import logging
import re
from email.utils import formatdate
from html import escape
from urllib.parse import quote

import oracledb
from fastapi import APIRouter, Request
from starlette.responses import PlainTextResponse, Response

from glm.api.auth_delay import mark_attempt
from glm.api.deps import registry
from glm.api.usage import record_usage
from glm.archive import fence as archive_fence
from glm.archive import links as archive_links
from glm.auth.grants import STANDARD_TOKEN_PATTERN
from glm.auth.owner import matches_owner
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import SESSION_LIMIT_MESSAGE, public_database_error, session_limit, transaction
from glm.dto import DatabaseInfo
from glm.ingest.settings import IngestSettings
from glm.joplin.format import VIRTUAL, InvalidItem, safe_path
from glm.joplin.io import BodyTooLarge, DiskResponse, receive, spool
from glm.mcp.auth import explain
from glm.store import joplin as store
from glm.store import tokens

prefix = ""
router = APIRouter()
METHODS = [
    "OPTIONS",
    "PROPFIND",
    "GET",
    "HEAD",
    "PUT",
    "DELETE",
    "MKCOL",
    "MOVE",
    "LOCK",
    "UNLOCK",
    "COPY",
    "PROPPATCH",
    "POST",
    "PATCH",
]
ALLOW = "OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL"
# One answer for a notebook that does not exist and for a token that does not work.
REFUSED = "The notebook address or the Joplin access token is not valid"


class DavError(Exception):
    def __init__(self, status: int, reason: str, headers: dict[str, str] | None = None) -> None:
        self.status, self.reason = status, reason
        self.headers = dict(headers) if headers else {}


class DavSessionLimit(DavError):
    def __init__(self) -> None:
        super().__init__(
            503, f"{SESSION_LIMIT_MESSAGE} (database_unreachable)", {"Retry-After": "30"}
        )


def response_xml(path: str, mtime: int = 0, size: int | None = 0, directory: bool = False) -> bytes:
    href = escape(quote(path, safe="/"))
    resource = "<d:collection/>" if directory else ""
    length = f"<d:getcontentlength>{size}</d:getcontentlength>" if size is not None else ""
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
        f"<d:getlastmodified>{formatdate(mtime, usegmt=True)}</d:getlastmodified>"
        f"{length}"
        f"<d:resourcetype>{resource}</d:resourcetype></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>\n"
    ).encode()


def byte_range(value: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or not any(match.groups()) or size == 0:
        raise DavError(416, "Unsatisfiable byte range")
    left, right = match.groups()
    start = int(left) if left else max(0, size - int(right))
    end = min(size - 1, int(right)) if left and right else size - 1
    if start >= size or end < start:
        raise DavError(416, "Unsatisfiable byte range")
    return start, end


@router.api_route("/dav/{nb}", methods=METHODS, include_in_schema=False)
@router.api_route("/dav/{nb}/{path:path}", methods=METHODS, include_in_schema=False)
async def dav(request: Request, nb: str, path: str = "") -> Response:
    try:
        return await handle(request, nb, path)
    except DavError as exc:
        headers = dict(exc.headers)
        if exc.status == 401:
            headers["WWW-Authenticate"] = 'Basic realm="google-lm Joplin"'
        return PlainTextResponse(exc.reason, exc.status, headers=headers)
    except BodyTooLarge as exc:
        logging.getLogger(__name__).warning("Joplin upload too large", exc_info=exc)
        return PlainTextResponse(
            "File exceeds the configured upload limit / 檔案超過上傳大小限制", 413
        )
    except (InvalidItem, ValueError) as exc:
        logging.getLogger(__name__).warning("Invalid Joplin item", exc_info=exc)
        return PlainTextResponse("Invalid Joplin item / Joplin 項目無效", 422)
    except MissingNotebookConfiguration as exc:
        logging.getLogger(__name__).warning("Joplin configuration unavailable", exc_info=exc)
        return PlainTextResponse(
            "Notebook configuration is unavailable / 筆記本設定無法使用 "
            "(notebook_configuration_unavailable)",
            503,
        )
    except store.TargetUnavailable as exc:
        logging.getLogger(__name__).warning("Joplin target unavailable", exc_info=exc)
        headers = {} if "disabled or retired" in str(exc) else {"Retry-After": "30"}
        return PlainTextResponse(
            "Joplin target temporarily unavailable or retired; check notebook status "
            "(target_unavailable)",
            503,
            headers=headers,
        )
    except (KeyError, oracledb.Error, TimeoutError, OSError) as exc:
        logging.getLogger(__name__).warning("Joplin target unavailable", exc_info=exc)
        if session_limit(exc):
            limit = DavSessionLimit()
            return PlainTextResponse(limit.reason, limit.status, headers=limit.headers)
        return PlainTextResponse(
            "Joplin target temporarily unavailable or retired; check notebook status "
            "(notebook_unreachable)",
            503,
            headers={"Retry-After": "30"},
        )


async def handle(request: Request, nb: str, path: str) -> Response:
    reg = registry(request)
    # Credentials come first: a caller that presents none, or presents a token nobody issued,
    # learns nothing about which notebooks exist or what state they are in.
    header = request.headers.get("authorization", "")
    try:
        scheme, encoded = header.split(" ", 1)
        if scheme.lower() != "basic":
            raise ValueError()
        username, password = base64.b64decode(encoded, validate=True).decode().split(":", 1)
        if not username or not password:
            raise ValueError()
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise DavError(401, REFUSED) from exc
    owner = matches_owner(reg.settings.owner_token, password.encode())
    mark_attempt(request, restricted=password.startswith(tokens.INGEST_PREFIX))
    if not owner and password.startswith(tokens.INGEST_PREFIX):
        raise DavError(403, "Publisher credentials require the publish API")
    if not owner and STANDARD_TOKEN_PATTERN.fullmatch(password) is None:
        raise DavError(401, REFUSED)
    entries = await reg.entries()
    if nb not in entries:
        raise DavError(401, REFUSED)
    generation = None
    if path.startswith("@"):  # A wipe permanently retires the original URL.
        first, _, path = path.partition("/")
        generation = first[1:]
    try:
        with archive_fence.operation():
            async with reg.connection(nb) as conn:
                token = await tokens.verify(conn, password, record_use=False)
    except (MissingNotebookConfiguration, oracledb.Error, TimeoutError, OSError, KeyError) as exc:
        # Keep the local diagnosis. This caller has not proved notebook access.
        logging.getLogger(__name__).warning(
            "Joplin token check failed: %s (%s)", nb, public_database_error(exc)
        )
        raise DavError(401, REFUSED) from None
    if token is None:
        raise DavError(401, REFUSED)
    if "ingest" in token.scopes:
        raise DavError(403, "Publisher credentials require the publish API")
    if "joplin" not in token.scopes:
        raise DavError(403, "Access token requires the joplin scope")
    record_usage(request, nb, token)
    config = entries.get(nb)
    try:
        info = await reg._list_entry(nb, config) if config and config.cloud else await reg.probe(nb)
    except MissingNotebookConfiguration:
        raise  # A credential-file decoding error is also an OSError.
    except (oracledb.Error, TimeoutError, OSError, KeyError) as exc:
        logging.getLogger(__name__).warning(
            "Joplin readiness check failed: %s (%s)", nb, public_database_error(exc)
        )
        if session_limit(exc):
            raise DavSessionLimit() from None
        info = DatabaseInfo(slug=nb, state="unreachable", error=type(exc).__name__)
    if info.state == "unreachable" and session_limit(info.error):
        raise DavSessionLimit()
    if info.state != "ready":
        logging.getLogger(__name__).warning(
            "Joplin authentication unavailable: %s state=%s", nb, info.state
        )
        notice = explain(nb, info, config)
        headers = {"Retry-After": str(notice.retry_after)} if notice.retry_after else {}
        raise DavError(503, f"{notice.reason} (notebook_{notice.state})", headers)
    async with reg.connection(nb) as conn:
        # Old addresses fail closed for every holder of a token, including GET info.json.
        store.check_target(await store.state(conn), generation)
    # The path is judged only for a caller whose token works, so that a malformed address
    # cannot be used to ask whether a notebook exists.
    path = safe_path(path)
    raw_path = request.scope.get("raw_path", b"").lower()
    if any(part in raw_path for part in (b"%2e", b"%2f", b"%5c", b"%25", b"%00")):
        raise DavError(422, "Encoded path separators and traversal are not allowed")
    actor = f"joplin:{token.name}"[:200]
    # Record real activity, including a read-only sync; use a short committed transaction.
    async with reg.connection(nb) as conn, transaction(conn):
        await store.activity(conn, request.headers.get("user-agent", ""))
    base = (
        request.scope.get("root_path", "")
        + f"/dav/{nb}/"
        + (f"@{generation}/" if generation else "")
    )
    method = request.method
    directory = path in VIRTUAL
    if method == "OPTIONS":
        return Response(status_code=200, headers={"DAV": "1", "Allow": ALLOW})
    if method == "MKCOL":
        return Response(status_code=405 if directory else 409, headers={"Allow": ALLOW})
    if method == "PROPFIND":
        if request.headers.get("depth", "0") not in {"0", "1"}:
            raise DavError(403, "Only Depth 0 and 1 are supported")
        # No XML parsing, external entities or DTD processing. Bound even ignored bodies.
        body = await receive(request.stream(), 65536)
        body.close()
        output = spool()
        try:
            output.write(b'<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:">\n')
            async with reg.connection(nb) as conn:
                epoch = await archive_links.dav_epoch(conn)
                if directory:
                    output.write(response_xml(base + (path + "/" if path else ""), directory=True))
                    if request.headers.get("depth", "0") == "1":
                        async for item in store.listing(conn, path, generation):
                            output.write(
                                response_xml(
                                    base + item["path"],
                                    max(item["mtime_s"], epoch)
                                    if item["path"].endswith(".md")
                                    else item["mtime_s"],
                                    None
                                    if epoch and item["path"].endswith(".md")
                                    else item["byte_size"],
                                )
                            )
                else:
                    found = await store.stat(conn, path, generation)
                    if not found:
                        raise DavError(404, "File not found")
                    output.write(
                        response_xml(
                            base + path,
                            max(found["mtime_s"], epoch)
                            if path.endswith(".md")
                            else found["mtime_s"],
                            None if epoch and path.endswith(".md") else found["byte_size"],
                        )
                    )
            output.write(b"</d:multistatus>")
            length = output.tell()
            return DiskResponse(
                output,
                media_type="application/xml",
                status_code=207,
                headers={"Content-Length": str(length), "Cache-Control": "no-store"},
            )
        except BaseException:
            output.close()
            raise
    if method in {"GET", "HEAD"}:
        if directory:
            raise DavError(405, "Use PROPFIND to list a directory")
        output = spool()
        try:
            async with reg.connection(nb) as conn:
                found = await store.download(conn, path, output, generation)
                if not found:
                    if path.startswith(".resource/"):
                        # An absent attachment is retryable; never let a client cache a 404 body.
                        raise DavError(
                            503,
                            "Attachment is not available yet; retry later (attachment_unavailable)",
                            {"Retry-After": "30"},
                        )
                    raise DavError(404, "File not found")
                await archive_links.dav(conn, path, output, found)
            size = found["byte_size"]
            headers = {
                "Last-Modified": formatdate(found["mtime_s"], usegmt=True),
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
            }
            start, end, status = 0, size - 1, 200
            if value := request.headers.get("range"):
                try:
                    start, end = byte_range(value, size)
                except DavError:
                    output.close()
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            headers["Content-Length"] = str(end - start + 1)
            media = (
                "application/octet-stream"
                if path.startswith(".resource/")
                else "text/plain; charset=utf-8"
            )
            if method == "HEAD":
                output.close()
                return Response(status_code=status, headers=headers, media_type=media)
            return DiskResponse(
                output,
                start=start,
                length=end - start + 1,
                status_code=status,
                headers=headers,
                media_type=media,
            )
        except BaseException:
            output.close()
            raise
    if method == "PUT":
        if directory:
            raise DavError(405, "Cannot replace a directory")
        limit = IngestSettings().max_bytes
        if int(request.headers.get("content-length", "0")) > limit:
            raise BodyTooLarge("File exceeds GLM_MAX_UPLOAD_MB")
        with await receive(request.stream(), limit) as file:
            async with reg.connection(nb) as conn, transaction(conn):
                result = await store.put(conn, path, file, actor, generation=generation)
        return Response(status_code=201 if result["created"] else 204)
    if method == "DELETE":
        if directory or path == "info.json":
            raise DavError(403, "Sync directories and info.json cannot be deleted")
        async with reg.connection(nb) as conn, transaction(conn):
            found = await store.delete(conn, path, actor, generation)
        return Response(status_code=204 if found else 404)
    return PlainTextResponse(
        "Method not supported by this Joplin sync target", 405, headers={"Allow": ALLOW}
    )
