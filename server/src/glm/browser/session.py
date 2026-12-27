"""Signed identity claims. Cookies contain neither bearer tokens nor database secrets."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Literal

from fastapi import Request
from pydantic import BaseModel, ValidationError

from glm.api.errors import APIError
from glm.browser.settings import BrowserSettings

COOKIE = "glm_session"
HEADER = "X-GLM-Request"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class Claims(BaseModel):
    kind: Literal["owner", "token"]
    actor: str
    notebook: str | None = None
    token_id: str | None = None
    expires: int


class SessionSigner:
    def __init__(self, settings: BrowserSettings, owner_token: str | None) -> None:
        self.settings = settings
        secret = settings.session_secret
        material = secret.get_secret_value() if secret else secrets.token_urlsafe(48)
        # Bind every signing key to owner-token rotation.
        owner = (owner_token or "").strip().encode()
        self.key = hashlib.sha256(("glm-browser-v1:" + material).encode() + owner).digest()

    def encode(self, claims: Claims) -> str:
        body = base64.urlsafe_b64encode(claims.model_dump_json().encode()).decode().rstrip("=")
        mac = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()
        return body + "." + mac

    def decode(self, value: str) -> Claims | None:
        try:
            body, mac = value.rsplit(".", 1)
            expected = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(mac, expected):
                return None
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            claims = Claims.model_validate(data)
            return claims if claims.expires > time.time() else None
        except (ValueError, TypeError, ValidationError, UnicodeError):
            return None


def signer(request: Request) -> SessionSigner:
    return request.app.state.browser_signer


def require_browser_header(request: Request) -> None:
    if request.headers.get(HEADER) != "1" or request.headers.get("sec-fetch-site") == "cross-site":
        raise APIError(403, "csrf_rejected", "Browser writes require X-GLM-Request: 1")
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        raise APIError(403, "csrf_rejected", "Cross-origin browser writes are not allowed")


def cookie_claims(request: Request) -> Claims | None:
    value = request.cookies.get(COOKIE)
    if not value:
        return None
    claims = signer(request).decode(value)
    if claims and request.method not in SAFE_METHODS:
        require_browser_header(request)
    return claims
