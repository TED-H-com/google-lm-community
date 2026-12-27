"""LINE Messaging API: raw-body HMAC verified by the ingress router."""

import time
import uuid
from dataclasses import replace
from typing import Any

from glm.channels.adapters import _http
from glm.channels.settings import Account
from glm.channels.types import Attachment, Capabilities, DeliveryError, Inbound

kind = "line"


class Line:
    capabilities = Capabilities(5000)

    def __init__(self, account: Account) -> None:
        self.account = account
        self.capabilities = replace(self.capabilities, max_file_bytes=account.max_file_bytes)
        self.root = (account.api_url or "https://api.line.me").rstrip("/")
        self.content_root = (account.content_url or "https://api-data.line.me").rstrip("/")
        self.headers = {"Authorization": f"Bearer {account.token.get_secret_value()}"}
        self.client_key = _http.account_key(account)
        self.last_ignored: str | None = None

    def receive(self, payload: dict[str, Any]) -> list[Inbound]:
        self.last_ignored = None
        try:
            return self._receive(payload)
        except Exception:
            self.last_ignored = "malformed_payload"
            return []

    def _receive(self, payload: dict[str, Any]) -> list[Inbound]:
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            self.last_ignored = "malformed_payload"
            return []
        result = []
        for event in payload["events"]:
            if not isinstance(event, dict):
                self.last_ignored = "malformed_event"
                continue
            event_type = event.get("type")
            if event_type != "message":
                if event_type in {
                    "join",
                    "leave",
                    "memberJoined",
                    "memberLeft",
                    "follow",
                    "unfollow",
                }:
                    self.last_ignored = "service_message"
                elif event_type == "unsend":
                    self.last_ignored = "edited_message"
                else:
                    self.last_ignored = "unknown_update"
                continue
            message, source = event.get("message"), event.get("source")
            if not isinstance(message, dict) or not isinstance(source, dict):
                self.last_ignored = "missing_fields"
                continue
            msg_type = message.get("type")
            if msg_type in {"sticker", "location"}:
                self.last_ignored = str(msg_type)
                continue
            if msg_type not in {"text", "image", "audio", "video", "file"}:
                self.last_ignored = "unsupported_message"
                continue
            chat = source.get("groupId") or source.get("roomId") or source.get("userId")
            msg_id = message.get("id")
            if not isinstance(chat, str) or not chat.strip() or msg_id in (None, ""):
                self.last_ignored = "missing_fields"
                continue
            files: list[Attachment] = []
            if msg_type in {"image", "audio", "video", "file"}:
                media = {"image": "image/jpeg", "audio": "audio/m4a", "video": "video/mp4"}
                fsize = message.get("fileSize")
                files.append(
                    Attachment(
                        id=str(msg_id)[:1024],
                        filename=message.get("fileName") or msg_type,
                        media_type=media.get(msg_type, "application/octet-stream"),
                        size=fsize if isinstance(fsize, int) and fsize >= 0 else None,
                    )
                )
            group = source.get("type") in {"group", "room"}
            mention_obj = message.get("mention")
            raw_mentionees = (
                mention_obj.get("mentionees") if isinstance(mention_obj, dict) else None
            )
            mentions = (
                [m for m in raw_mentionees if isinstance(m, dict)]
                if isinstance(raw_mentionees, list)
                else []
            )
            addressed = not group or any(m.get("isSelf") for m in mentions)
            # A quoted message is addressed only when the bot's known ID is identified.
            quoted = message.get("quotedMessage")
            addressed |= bool(
                self.account.bot_id
                and isinstance(quoted, dict)
                and quoted.get("senderId") == self.account.bot_id
            )
            raw_text = message.get("text", "")
            text = raw_text if isinstance(raw_text, str) else ""
            # LINE mention offsets use UTF-16. Delete only mentions of this bot,
            # from right to left, before parsing commands in group messages.
            encoded = text.encode("utf-16-le")
            for mention in sorted(
                mentions,
                key=lambda m: m.get("index", 0) if isinstance(m.get("index"), int) else 0,
                reverse=True,
            ):
                if mention.get("isSelf"):
                    idx = mention.get("index")
                    length = mention.get("length")
                    if isinstance(idx, int) and isinstance(length, int) and idx >= 0 and length > 0:
                        start = idx * 2
                        end = start + length * 2
                        if end <= len(encoded):
                            encoded = encoded[:start] + encoded[end:]
            text = encoded.decode("utf-16-le", errors="replace").strip()[:16000]
            if not text and not files:
                self.last_ignored = "empty_message"
                continue
            raw_ts = event.get("timestamp")
            reply_tok = event.get("replyToken")
            result.append(
                Inbound(
                    id=str(msg_id)[:200],
                    chat=chat[:100],
                    user=str(source.get("userId", ""))[:200],
                    text=text,
                    group=group,
                    addressed=addressed,
                    attachments=files[:10],
                    reply_token=reply_tok[:1024]
                    if isinstance(reply_tok, str) and reply_tok
                    else None,
                    timestamp=raw_ts / 1000 if isinstance(raw_ts, int | float) else None,
                )
            )
        return result

    async def send(self, event: Inbound, text: str, *, suggestions: list[str], key: str) -> str:
        message: dict[str, Any] = {"type": "text", "text": text}
        if suggestions:
            message["quickReply"] = {
                "items": [
                    {
                        "type": "action",
                        "action": {"type": "message", "label": value[:20], "text": value[:300]},
                    }
                    for value in suggestions[:3]
                ]
            }
        data: dict[str, Any] = {"messages": [message]}
        fresh = bool(event.reply_token and event.timestamp and time.time() - event.timestamp < 45)
        endpoint = "reply" if fresh else "push"
        data["replyToken" if fresh else "to"] = event.reply_token if fresh else event.chat
        push_headers = {
            **self.headers,
            "X-Line-Retry-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        }
        try:
            await _http.request(
                "POST",
                f"{self.root}/v2/bot/message/{endpoint}",
                data=data,
                headers=self.headers if fresh else push_headers,
                client_key=self.client_key,
            )
        except DeliveryError as exc:
            if fresh and str(exc) == "platform_http_400":
                data.pop("replyToken", None)
                data["to"] = event.chat
                await _http.request(
                    "POST",
                    f"{self.root}/v2/bot/message/push",
                    data=data,
                    headers=push_headers,
                    client_key=self.client_key,
                )
            elif str(exc) != "platform_http_409":  # Retry key already accepted.
                raise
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
        if not event.group:
            await _http.request(
                "POST",
                f"{self.root}/v2/bot/chat/loading/start",
                headers=self.headers,
                data={"chatId": event.chat, "loadingSeconds": 20},
                client_key=self.client_key,
            )

    async def download(self, attachment: Attachment) -> bytes:
        if attachment.size and attachment.size > self.capabilities.max_file_bytes:
            raise DeliveryError("file_too_large", permanent=True)
        if not attachment.id.isalnum():
            raise DeliveryError("invalid_file_id", permanent=True)
        return await _http.download(
            f"{self.content_root}/v2/bot/message/{attachment.id}/content",
            self.capabilities.max_file_bytes,
            self.headers,
            client_key=self.client_key,
        )

    async def check(self) -> dict[str, Any]:
        me = await _http.request(
            "GET", f"{self.root}/v2/bot/info", headers=self.headers, client_key=self.client_key
        )
        state = await _http.request(
            "GET",
            f"{self.root}/v2/bot/channel/webhook/endpoint",
            headers=self.headers,
            client_key=self.client_key,
        )
        return {
            "healthy": True,
            "bot_id": str(me.get("userId", "") or self.account.bot_id),
            "bot_name": me.get("displayName", ""),
            "webhook": bool(state.get("active")),
            "webhook_url": _http.public_webhook_url(state.get("endpoint") or ""),
        }


build = Line
