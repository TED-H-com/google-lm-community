"""Reject restricted credentials before any router, middleware, body or notebook lookup."""

import base64
import binascii
import json
import logging
import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from glm.auth.owner import matches_owner_authorization
from glm.db.registry import DatabaseRegistry
from glm.store.tokens import INGEST_PREFIX

KEY_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._~-]{0,199}"
KEY = re.compile(KEY_PATTERN)
DOCUMENTS = re.compile(r"/api/v1/notebooks/[^/]+/publish/documents")
DOCUMENT = re.compile(rf"/api/v1/notebooks/[^/]+/publish/documents/{KEY_PATTERN}")
RECEIPT = re.compile(r"/api/v1/notebooks/[^/]+/publish/receipts/[0-9A-HJKMNP-TV-Z]{26}")
PRODUCER = re.compile(r"/api/v1/notebooks/[^/]+/publish/producer")


def publisher_path(method: str, path: str) -> bool:
    return bool(
        method in {"GET", "PUT", "DELETE"}
        and DOCUMENT.fullmatch(path)
        or method == "GET"
        and (DOCUMENTS.fullmatch(path) or RECEIPT.fullmatch(path) or PRODUCER.fullmatch(path))
    )


def restricted(header: str) -> bool:
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer":
        return value.strip().startswith(INGEST_PREFIX)
    if scheme.lower() == "basic":
        try:
            return (
                base64.b64decode(value, validate=True)
                .decode()
                .partition(":")[2]
                .startswith(INGEST_PREFIX)
            )
        except (ValueError, UnicodeError, binascii.Error):
            return False
    return False


class PublisherGate:
    def __init__(self, app: ASGIApp, registry: DatabaseRegistry) -> None:
        self.app = app
        self.registry = registry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            auth = [
                v.decode("latin1")
                for k, v in scope.get("headers", [])
                if k.lower() == b"authorization"
            ]
            path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
            method = scope.get("method", "")
            owner = len(auth) == 1 and matches_owner_authorization(
                self.registry.settings.owner_token, auth[0].encode("latin1")
            )
            denied = len(auth) > 1 or (
                not owner
                and any(restricted(h) for h in auth)
                and not (
                    method == "GET"
                    and path in {"/health", "/api/v1/health"}
                    or publisher_path(method, path)
                    and auth[0].lower().startswith("bearer ")
                )
            )
            if denied:
                if len(auth) == 1 and restricted(auth[0]):
                    state = scope.setdefault("state", {})
                    state["glm_auth_attempt"] = state["glm_auth_restricted"] = True
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    result = JSONResponse(
                        {
                            "type": "about:blank",
                            "title": "Insufficient scope",
                            "status": 403,
                            "code": "insufficient_scope",
                            "detail": "Publisher credentials require the publish API",
                        },
                        status_code=403,
                        media_type="application/problem+json",
                        headers={"Cache-Control": "no-store"},
                    )
                    await result(scope, receive, send)
                return
            if scope["type"] == "http" and publisher_path(method, path):
                await self.publication(scope, receive, send)
                return
        await self.app(scope, receive, send)

    async def publication(self, scope: Scope, receive: Receive, send: Send) -> None:
        """A last content-free projection, including exceptions outside router dependencies."""
        status = 503
        raw = bytearray()
        retry_after: str | None = None

        async def capture(message: Message) -> None:
            nonlocal status, retry_after
            if message["type"] == "http.response.start":
                status = message["status"]
                for key, value in message.get("headers", []):
                    if key.lower() == b"retry-after" and value.isdigit():
                        retry_after = value.decode("ascii")
            elif message["type"] == "http.response.body" and len(raw) <= 262144:
                raw.extend(message.get("body", b""))

        try:
            await self.app(scope, receive, capture)
            body = json.loads(raw) if len(raw) <= 262144 else None
        except Exception:
            logging.getLogger(__name__).warning("Publisher operation unavailable", exc_info=True)
            body, status = None, 503
        result = safe_response(status, body)
        if result.status_code == 503 and retry_after is not None:
            result.headers["Retry-After"] = retry_after
        await result(scope, receive, send)


FAILURES = {
    "input_too_large",
    "unsupported_media",
    "extraction_failed",
    "processing_failed",
    "cancelled",
    "owner_modified",
    "owner_deleted",
}
STATES = {"queued", "processing", "ready", "failed", "cancelled", "retracted", "blocked"}
ERRORS = {
    "unauthorized": 401,
    "notebook_configuration_unavailable": 503,
    "publish_attestation_forbidden": 403,
    "not_found": 404,
    "invalid_publish_request": 422,
    "publish_approval_invalid": 422,
    "validation_error": 422,
    "input_too_large": 413,
    "publish_timeout": 408,
    "publish_version_conflict": 409,
    "publish_in_progress": 409,
    "publish_identity_conflict": 409,
    "publish_owner_modified": 409,
    "publish_owner_deleted": 409,
    "publish_pending_limit": 429,
    "publish_storage_limit": 429,
}


def _receipt_keys(body: dict, required: set[str]) -> bool:
    """The only optional evidence fields are a complete hash/length pair."""
    if set(body) == required:
        return True
    return (
        set(body) == required | {"content_sha256", "chars"}
        and isinstance(body["content_sha256"], str)
        and re.fullmatch(r"[0-9a-f]{64}", body["content_sha256"]) is not None
        and type(body["chars"]) is int
        and 0 <= body["chars"] < 10**12
    )


def _valid_status_body(body: object, *, with_key: bool = False) -> bool:
    if not isinstance(body, dict):
        return False
    base_keys = {"receipt", "version", "state", "failure"}
    if with_key:
        base_keys = {"doc_key", *base_keys}
        if not isinstance(body.get("doc_key"), str) or not KEY.fullmatch(body["doc_key"]):
            return False
    if with_key or "approved" in body:
        if type(body.get("approved")) is not bool:
            return False
        base_keys.add("approved")
    if "owner_changed" in body:
        if body["owner_changed"] is not True:
            return False
        base_keys.add("owner_changed")
    if not _receipt_keys(body, base_keys):
        return False
    receipt = body.get("receipt")
    version = body.get("version")
    failure = body.get("failure")
    return bool(
        isinstance(receipt, str)
        and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", receipt)
        and type(version) is int
        and version >= 1
        and isinstance(body["state"], str)
        and body["state"] in STATES
        and (
            failure is None
            or isinstance(failure, dict)
            and set(failure) == {"code"}
            and isinstance(failure["code"], str)
            and failure["code"] in FAILURES
        )
    )


def safe_response(status: int, body: object) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if isinstance(body, dict):
        if (
            status == 200
            and set(body) == {"name", "can_attest", "restore_id"}
            and isinstance(body["name"], str)
            and bool(body["name"])
            and type(body["can_attest"]) is bool
            and (
                body["restore_id"] is None
                or (
                    isinstance(body["restore_id"], str)
                    and bool(re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", body["restore_id"]))
                )
            )
        ):
            return JSONResponse(body, status_code=status, headers=headers)
        if (
            status == 200
            and set(body) == {"items", "next_cursor"}
            and isinstance(body["items"], list)
            and len(body["items"]) <= 500
            and all(_valid_status_body(item, with_key=True) for item in body["items"])
            and (
                body["next_cursor"] is None
                or (
                    isinstance(body["next_cursor"], str)
                    and bool(KEY.fullmatch(body["next_cursor"]))
                )
            )
        ):
            return JSONResponse(body, status_code=status, headers=headers)
        receipt = body.get("receipt")
        version = body.get("version")
        valid = (
            isinstance(receipt, str)
            and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", receipt)
            and type(version) is int
            and version >= 1
        )
        if valid and status in {200, 202}:
            if _receipt_keys(body, {"receipt", "version", "accepted"}) and body["accepted"] is True:
                return JSONResponse(body, status_code=status, headers=headers)
            if _valid_status_body(body):
                return JSONResponse(body, status_code=status, headers=headers)
        code = body.get("code")
        if isinstance(code, str) and ERRORS.get(code) == status:
            clean = {
                "type": "about:blank",
                "title": "Publish conflict"
                if status == 409
                else "Notebook configuration unavailable / 筆記本設定無法使用"
                if code == "notebook_configuration_unavailable"
                else code.replace("_", " ").capitalize(),
                "status": status,
                "code": code,
            }
            if status == 409 and (
                body.get("current_version") is None or type(body.get("current_version")) is int
            ):
                clean["current_version"] = body.get("current_version")
            if status == 401:
                headers["WWW-Authenticate"] = "Bearer"
            return JSONResponse(
                clean, status_code=status, media_type="application/problem+json", headers=headers
            )
    return JSONResponse(
        {
            "type": "about:blank",
            "title": "Publisher unavailable",
            "status": 503,
            "code": "publish_unavailable",
        },
        status_code=503,
        media_type="application/problem+json",
        headers=headers,
    )
