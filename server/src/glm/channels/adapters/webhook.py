"""Small authenticated JSON bridge. Outbound consumers dedupe Idempotency-Key."""

import hashlib
import hmac
import json
import time
from dataclasses import replace
from typing import Any

from glm.channels.adapters import _http
from glm.channels.settings import Account
from glm.channels.types import Attachment, Capabilities, DeliveryError, Inbound
from glm.ingest.fetch import fetch
from glm.ingest.settings import IngestSettings

kind = "webhook"


class Webhook:
    capabilities = Capabilities(16000)

    def __init__(self, account: Account) -> None:
        self.account = account
        self.capabilities = replace(self.capabilities, max_file_bytes=account.max_file_bytes)
        self.client_key = _http.account_key(account)

    def receive(self, payload: dict[str, Any]) -> list[Inbound]:
        return [Inbound.model_validate(payload)]

    async def send(self, event: Inbound, text: str, *, suggestions: list[str], key: str) -> str:
        if not self.account.outbound_url:
            return key  # Synchronous/SSE clients read the durable response instead.
        data = json.dumps(
            {"id": key, "chat": event.chat, "text": text, "suggestions": suggestions},
            ensure_ascii=False,
        ).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(
            self.account.secret.get_secret_value().encode(),
            stamp.encode() + b"." + data,
            hashlib.sha256,
        ).hexdigest()
        await _http.request(
            "POST",
            self.account.outbound_url,
            content=data,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": key,
                "X-GLM-Timestamp": stamp,
                "X-GLM-Signature": "sha256=" + signature,
            },
            client_key=self.client_key,
        )
        return key

    async def edit(
        self,
        event: Inbound,
        message_id: str,
        text: str,
        *,
        suggestions: list[str] | None = None,
        key: str = "",
    ) -> None:
        return None

    async def typing(self, event: Inbound) -> None:
        return None

    async def download(self, attachment: Attachment) -> bytes:
        if not attachment.url:
            raise DeliveryError("attachment_url_required", permanent=True)
        if attachment.size and attachment.size > self.capabilities.max_file_bytes:
            raise DeliveryError("file_too_large", permanent=True)
        result = await fetch(
            attachment.url,
            IngestSettings(max_upload_mb=self.capabilities.max_file_bytes / 1024 / 1024),
        )
        return result.data

    async def check(self) -> dict[str, Any]:
        return {
            "healthy": True,
            "bot_id": self.account.bot_id,
            "bot_name": self.account.bot_name or "webhook",
            "webhook": True,
            "webhook_url": _http.public_webhook_url(self.account.outbound_url or ""),
            "detail": "Configuration validated; no remote health protocol",
        }


build = Webhook
