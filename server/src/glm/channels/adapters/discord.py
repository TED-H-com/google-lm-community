"""Discord REST delivery and normalization; optional discord.py owns gateway connections."""

import hashlib
import re
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from glm.channels import render
from glm.channels.adapters import _http
from glm.channels.settings import Account
from glm.channels.types import Attachment, Capabilities, DeliveryError, Inbound

kind = "discord"

# Discord snowflake: milliseconds since 2015-01-01T00:00:00Z occupy the top bits.
_DISCORD_EPOCH_MS = 1_420_070_400_000


def _snowflake_time(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    if isinstance(value, str):
        if not value.isdigit():
            return None
        value = int(value)
    if value < 0:
        return None
    return ((value >> 22) + _DISCORD_EPOCH_MS) / 1000


class Discord:
    capabilities = Capabilities(2000, edits=True, markup="discord", edit_interval=1.5)

    def __init__(self, account: Account) -> None:
        self.account = account
        self.capabilities = replace(self.capabilities, max_file_bytes=account.max_file_bytes)
        self.root = (account.api_url or "https://discord.com/api/v10").rstrip("/")
        self.headers = {"Authorization": f"Bot {account.token.get_secret_value()}"}
        self.bot_id = account.bot_id
        self.client_key = _http.account_key(account)
        self.last_ignored: str | None = None

    def receive(self, payload: dict[str, Any]) -> list[Inbound]:
        self.last_ignored = None
        try:
            return self._receive(payload)
        except Exception:
            self.last_ignored = "malformed_payload"
            return []

    def _interaction_body(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("t") == "INTERACTION_CREATE":
            body = payload.get("d")
            return body if isinstance(body, dict) else {}
        if payload.get("t"):
            return None
        if payload.get("type") in {2, 3, 4, 5} and isinstance(payload.get("data"), dict):
            return payload
        return None

    def _interaction(self, body: dict[str, Any]) -> list[Inbound]:
        raw_id = body.get("id")
        channel_id = body.get("channel_id")
        if raw_id in (None, "") or channel_id in (None, ""):
            self.last_ignored = "missing_fields"
            return []
        user = body.get("user")
        if not isinstance(user, dict):
            member = body.get("member")
            user = member.get("user") if isinstance(member, dict) else None
        if not isinstance(user, dict):
            user = {}
        if user.get("bot"):
            self.last_ignored = "bot_sender"
            return []
        payload_data = body.get("data")
        data = payload_data if isinstance(payload_data, dict) else {}
        name = data.get("name")
        if isinstance(name, str) and name:
            parts = [f"/{name}"]
            options = data.get("options")
            if isinstance(options, list):
                for option in options:
                    if isinstance(option, dict) and isinstance(option.get("value"), str):
                        parts.append(option["value"])
            text = " ".join(parts)
        else:
            custom = data.get("custom_id")
            text = custom if isinstance(custom, str) else ""
        text = text[:16000]
        if not text:
            self.last_ignored = "empty_message"
            return []
        locale = body.get("locale")
        return [
            Inbound(
                id=str(raw_id)[:200],
                chat=str(channel_id)[:100],
                user=str(user.get("id", ""))[:200],
                text=text,
                group=bool(body.get("guild_id")),
                language="zh-Hant" if isinstance(locale, str) and locale.startswith("zh") else "en",
                addressed=True,
                timestamp=_snowflake_time(raw_id),
            )
        ]

    def _receive(self, payload: dict[str, Any]) -> list[Inbound]:
        if not isinstance(payload, dict):
            self.last_ignored = "malformed_payload"
            return []
        interaction = self._interaction_body(payload)
        if interaction is not None:
            return self._interaction(interaction)
        if payload.get("t") and payload.get("t") not in {"MESSAGE_CREATE", "INTERACTION_CREATE"}:
            self.last_ignored = (
                "edited_message" if payload.get("t") == "MESSAGE_UPDATE" else "unknown_update"
            )
            return []
        if payload.get("edited_timestamp"):
            self.last_ignored = "edited_message"
            return []
        msg_type = payload.get("type", 0)
        if msg_type not in {0, 19, 20, 21}:
            self.last_ignored = "service_message"
            return []
        author = payload.get("author")
        if isinstance(author, dict) and author.get("bot"):
            self.last_ignored = "bot_sender"
            return []
        msg_id = payload.get("id")
        channel_id = payload.get("channel_id")
        if msg_id in (None, "") or channel_id in (None, ""):
            self.last_ignored = "missing_fields"
            return []
        group = bool(payload.get("guild_id"))
        raw_content = payload.get("content")
        raw_attachments = payload.get("attachments")
        snapshots = payload.get("message_snapshots")
        if not raw_content and not raw_attachments and isinstance(snapshots, list) and snapshots:
            first_snap = snapshots[0]
            snap_msg = first_snap.get("message") if isinstance(first_snap, dict) else None
            if isinstance(snap_msg, dict):
                raw_content = snap_msg.get("content")
                raw_attachments = snap_msg.get("attachments")
        text = str(raw_content) if isinstance(raw_content, str) else ""
        raw_mentions = payload.get("mentions")
        mentions = (
            [m for m in raw_mentions if isinstance(m, dict)]
            if isinstance(raw_mentions, list)
            else []
        )
        mentioned = bool(self.bot_id and any(str(m.get("id")) == self.bot_id for m in mentions))
        ref_msg = payload.get("referenced_message")
        ref_author = ref_msg.get("author") if isinstance(ref_msg, dict) else None
        reply = str(ref_author.get("id", "")) if isinstance(ref_author, dict) else ""
        if self.bot_id:
            text = re.sub(r"<@!?" + re.escape(self.bot_id) + ">", "", text).strip()
        text = text[:16000]
        files: list[Attachment] = []
        if isinstance(raw_attachments, list):
            for a in raw_attachments:
                if (
                    isinstance(a, dict)
                    and a.get("id") not in (None, "")
                    and isinstance(a.get("url"), str)
                ):
                    fsize = a.get("size")
                    files.append(
                        Attachment(
                            id=str(a["id"])[:1024],
                            filename=a.get("filename") or "attachment",
                            size=fsize if isinstance(fsize, int) and fsize >= 0 else None,
                            url=a["url"][:4096],
                            media_type=a.get("content_type") or "application/octet-stream",
                        )
                    )
        if not text and not files:
            if payload.get("sticker_items") or payload.get("stickers"):
                self.last_ignored = "sticker"
            elif payload.get("poll"):
                self.last_ignored = "poll"
            else:
                self.last_ignored = "empty_message"
            return []
        locale = payload.get("locale")
        title = payload.get("channel_name")
        return [
            Inbound(
                id=str(msg_id)[:200],
                chat=str(channel_id)[:100],
                user=str(author.get("id", ""))[:200] if isinstance(author, dict) else "",
                text=text,
                title=str(title)[:240] if isinstance(title, str) else "",
                group=group,
                language="zh-Hant" if isinstance(locale, str) and locale.startswith("zh") else "en",
                addressed=not group or mentioned or bool(self.bot_id and reply == self.bot_id),
                attachments=files[:10],
                timestamp=_snowflake_time(msg_id),
            )
        ]

    @staticmethod
    def body(text: str) -> dict[str, Any]:
        references = None
        if isinstance(text, render.AnswerText):
            text, references = text.body, text.references
        result: dict[str, Any] = {
            "content": render.discord(text),
            "allowed_mentions": {"parse": [], "replied_user": False},
        }
        if references:
            result["embeds"] = [{"description": render.discord(references)}]
        return result

    async def send(self, event: Inbound, text: str, *, suggestions: list[str], key: str) -> str:
        data = self.body(text)
        nonce = str(int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big"))
        data.update({"nonce": nonce, "enforce_nonce": True})
        result = await _http.request(
            "POST",
            f"{self.root}/channels/{event.chat}/messages",
            headers=self.headers,
            data=data,
            client_key=self.client_key,
        )
        return str(result["id"])

    async def edit(
        self,
        event: Inbound,
        message_id: str,
        text: str,
        *,
        suggestions: list[str] | None = None,
        key: str = "",
    ) -> None:
        await _http.request(
            "PATCH",
            f"{self.root}/channels/{event.chat}/messages/{message_id}",
            headers=self.headers,
            data=self.body(text),
            client_key=self.client_key,
        )

    async def typing(self, event: Inbound) -> None:
        await _http.request(
            "POST",
            f"{self.root}/channels/{event.chat}/typing",
            headers=self.headers,
            client_key=self.client_key,
        )

    async def download(self, attachment: Attachment) -> bytes:
        if attachment.size and attachment.size > self.capabilities.max_file_bytes:
            raise DeliveryError("file_too_large", permanent=True)
        url = urlsplit(attachment.url or "")
        if url.scheme != "https" or url.hostname not in {
            "cdn.discordapp.com",
            "media.discordapp.net",
        }:
            raise DeliveryError("invalid_attachment_url", permanent=True)
        target = (
            self.account.content_url.rstrip("/") + url.path + ("?" + url.query if url.query else "")
            if self.account.content_url
            else attachment.url or ""
        )
        return await _http.download(
            target, self.capabilities.max_file_bytes, client_key=self.client_key
        )

    async def check(self) -> dict[str, Any]:
        me = await _http.request(
            "GET", f"{self.root}/users/@me", headers=self.headers, client_key=self.client_key
        )
        self.bot_id = str(me["id"])
        return {
            "healthy": True,
            "bot_id": self.bot_id,
            "bot_name": me.get("username", ""),
            "webhook": False,
            "webhook_url": "",
        }


build = Discord
