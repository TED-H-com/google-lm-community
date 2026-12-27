"""Telegram Bot API: UTF-16 entities, durable-before-offset polling, secret-header webhooks."""

from dataclasses import replace
from typing import Any
from urllib.parse import quote

from glm.channels import render
from glm.channels.adapters import _http
from glm.channels.settings import Account
from glm.channels.types import Attachment, Capabilities, DeliveryError, Inbound

kind = "telegram"


class Telegram:
    capabilities = Capabilities(4096, edits=True, markup="html")
    _SERVICE_FIELDS = frozenset(
        {
            "new_chat_members",
            "left_chat_member",
            "new_chat_title",
            "new_chat_photo",
            "delete_chat_photo",
            "group_chat_created",
            "supergroup_chat_created",
            "channel_chat_created",
            "message_auto_delete_timer_changed",
            "migrate_to_chat_id",
            "migrate_from_chat_id",
            "pinned_message",
            "forum_topic_created",
            "forum_topic_closed",
            "forum_topic_reopened",
        }
    )
    _UNSUPPORTED_MEDIA = (
        ("sticker", "sticker"),
        ("poll", "poll"),
        ("location", "location"),
        ("venue", "location"),
        ("contact", "contact"),
        ("dice", "unsupported_message"),
        ("game", "unsupported_message"),
        ("invoice", "unsupported_message"),
        ("successful_payment", "unsupported_message"),
        ("story", "unsupported_message"),
        ("video_note", "unsupported_message"),
        ("animation", "unsupported_message"),
    )

    def __init__(self, account: Account) -> None:
        self.account = account
        self.capabilities = replace(self.capabilities, max_file_bytes=account.max_file_bytes)
        self.root = (account.api_url or "https://api.telegram.org").rstrip("/")
        self.token = account.token.get_secret_value()
        self.bot_id, self.bot_name = account.bot_id, account.bot_name
        self.client_key = _http.account_key(account)
        self.last_ignored: str | None = None

    async def call(
        self, method: str, data: dict[str, Any] | None = None, request_timeout: float | None = None
    ) -> Any:
        result = await _http.request(
            "POST",
            f"{self.root}/bot{self.token}/{method}",
            data=data or {},
            request_timeout=request_timeout,
            client_key=self.client_key,
        )
        if not result.get("ok", False):
            if result.get("error_code") in {401, 404}:
                raise DeliveryError("platform_http_401", permanent=True)
            raise DeliveryError("telegram_rejected", permanent=True)
        return result.get("result")

    def receive(self, payload: dict[str, Any]) -> list[Inbound]:
        self.last_ignored = None
        try:
            return self._receive(payload)
        except Exception:
            self.last_ignored = "malformed_payload"
            return []

    def _receive(self, payload: dict[str, Any]) -> list[Inbound]:
        if not isinstance(payload, dict):
            self.last_ignored = "malformed_payload"
            return []
        raw_cb = payload.get("callback_query")
        callback = raw_cb if isinstance(raw_cb, dict) else None
        raw_msg = callback.get("message") if callback else payload.get("message")
        message = raw_msg if isinstance(raw_msg, dict) else None
        if not message:
            if "edited_message" in payload or "edited_channel_post" in payload:
                self.last_ignored = "edited_message"
            elif "channel_post" in payload:
                self.last_ignored = "channel_post"
            elif "poll" in payload or "poll_answer" in payload:
                self.last_ignored = "poll"
            else:
                self.last_ignored = "unknown_update"
            return []
        raw_sender = callback.get("from") if callback else message.get("from")
        sender = raw_sender if isinstance(raw_sender, dict) else {}
        if sender.get("is_bot") and not callback:
            self.last_ignored = "bot_sender"
            return []
        if not callback and any(k in message for k in self._SERVICE_FIELDS):
            self.last_ignored = "service_message"
            return []
        chat = message.get("chat")
        raw_id = callback.get("id") if callback else message.get("message_id")
        if not isinstance(chat, dict) or chat.get("id") in (None, "") or raw_id in (None, ""):
            self.last_ignored = "missing_fields"
            return []
        raw_text = (
            callback.get("data", "")
            if callback
            else (message.get("text") or message.get("caption") or "")
        )
        text = str(raw_text)[:16000] if isinstance(raw_text, str) else ""
        group = chat.get("type") != "private"
        reply_msg = message.get("reply_to_message")
        reply_from = reply_msg.get("from") if isinstance(reply_msg, dict) else None
        reply = str(reply_from.get("id", "")) if isinstance(reply_from, dict) else ""
        mention = f"@{self.bot_name}" if self.bot_name else ""
        addressed = (
            not group
            or bool(callback)
            or bool(self.bot_id and reply == self.bot_id)
            or bool(mention and mention.lower() in text.lower())
        )
        if mention:
            import re

            text = re.sub(re.escape(mention), "", text, flags=re.IGNORECASE).strip()
        files: list[Attachment] = []
        for field in ("document", "audio", "voice", "video"):
            file = message.get(field)
            if isinstance(file, dict):
                fid = file.get("file_id")
                if isinstance(fid, str) and fid.strip():
                    fsize = file.get("file_size")
                    files.append(
                        Attachment(
                            id=fid[:1024],
                            filename=file.get("file_name") or field,
                            media_type=file.get("mime_type") or "application/octet-stream",
                            size=fsize if isinstance(fsize, int) and fsize >= 0 else None,
                        )
                    )
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            photo = photos[-1]
            if isinstance(photo, dict):
                fid = photo.get("file_id")
                if isinstance(fid, str) and fid.strip():
                    fsize = photo.get("file_size")
                    files.append(
                        Attachment(
                            id=fid[:1024],
                            filename="photo.jpg",
                            media_type="image/jpeg",
                            size=fsize if isinstance(fsize, int) and fsize >= 0 else None,
                        )
                    )
        if not text and not files:
            for key, reason in self._UNSUPPORTED_MEDIA:
                if key in message:
                    self.last_ignored = reason
                    return []
            self.last_ignored = "empty_message"
            return []
        title = chat.get("title") or chat.get("first_name") or str(chat["id"])
        lang_code = sender.get("language_code")
        # Callback queries have no event time. Edited messages keep `date`, not `edit_date`.
        raw_date = None if callback else message.get("date")
        timestamp = (
            float(raw_date)
            if isinstance(raw_date, int | float) and not isinstance(raw_date, bool)
            else None
        )
        return [
            Inbound(
                id=str(raw_id)[:200],
                chat=str(chat["id"])[:100],
                user=str(sender.get("id", ""))[:200],
                text=text[:16000],
                title=str(title)[:240],
                language="zh-Hant"
                if isinstance(lang_code, str) and lang_code.startswith("zh")
                else "en",
                group=group,
                addressed=addressed,
                attachments=files[:10],
                callback_query_id=str(raw_id)[:200] if callback else None,
                timestamp=timestamp,
            )
        ]

    @staticmethod
    def _suggest_callback(key: str, index: int) -> str:
        answer_id = key.split(":", 1)[0] if key else ""
        if answer_id and len(answer_id) <= 48:
            return f"/suggest {answer_id} {index}"
        return f"/suggest {index}"

    async def answer_callback(self, callback_query_id: str) -> None:
        await self.call("answerCallbackQuery", {"callback_query_id": callback_query_id})

    async def send(self, event: Inbound, text: str, *, suggestions: list[str], key: str) -> str:
        plain_text, entities = render.telegram(text)
        data: dict[str, Any] = {
            "chat_id": event.chat,
            "text": plain_text,
            "entities": entities,
            "link_preview_options": {"is_disabled": True},
        }
        if suggestions:
            data["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": value[:60], "callback_data": self._suggest_callback(key, i)}]
                    for i, value in enumerate(suggestions[:3], 1)
                ]
            }
        result = await self.call("sendMessage", data)
        return str(result["message_id"])

    async def edit(
        self,
        event: Inbound,
        message_id: str,
        text: str,
        *,
        suggestions: list[str] | None = None,
        key: str = "",
    ) -> None:
        plain_text, entities = render.telegram(text)
        await self.call(
            "editMessageText",
            {
                "chat_id": event.chat,
                "message_id": message_id,
                "text": plain_text,
                "entities": entities,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {
                    "inline_keyboard": [
                        [{"text": value[:60], "callback_data": self._suggest_callback(key, i)}]
                        for i, value in enumerate(suggestions or [], 1)
                    ]
                },
            },
        )

    async def typing(self, event: Inbound) -> None:
        await self.call("sendChatAction", {"chat_id": event.chat, "action": "typing"})

    async def download(self, attachment: Attachment) -> bytes:
        if attachment.size and attachment.size > self.capabilities.max_file_bytes:
            raise DeliveryError("file_too_large", permanent=True)
        file = await self.call("getFile", {"file_id": attachment.id})
        if file.get("file_size", 0) > self.capabilities.max_file_bytes:
            raise DeliveryError("file_too_large", permanent=True)
        path = file.get("file_path", "")
        if not path or ".." in path.split("/") or path.startswith("/"):
            raise DeliveryError("invalid_file_path", permanent=True)
        return await _http.download(
            f"{self.root}/file/bot{self.token}/{quote(path, safe='/')}",
            self.capabilities.max_file_bytes,
            client_key=self.client_key,
        )

    async def check(self) -> dict[str, Any]:
        me = await self.call("getMe")
        state = await self.call("getWebhookInfo")
        self.bot_id, self.bot_name = str(me["id"]), me.get("username", "")
        webhook_url = _http.public_webhook_url(str(state.get("url") or ""))
        return {
            "healthy": True,
            "bot_id": self.bot_id,
            "bot_name": self.bot_name,
            "webhook": bool(webhook_url),
            "webhook_url": webhook_url,
        }

    async def register(self) -> None:
        for language, description in (("en", "Ask your notebook"), ("zh", "向筆記本提問")):
            await self.call(
                "setMyCommands",
                {
                    "language_code": language,
                    "commands": [
                        {"command": c, "description": f"{description}: /{c}"}
                        for c in (
                            "help",
                            "pair",
                            "notebooks",
                            "use",
                            "new",
                            "stop",
                            "sources",
                            "note",
                            "model",
                            "digest",
                            "status",
                            "unbind",
                            "language",
                        )
                    ],
                },
            )


build = Telegram
