"""Local platform protocol peers. No credential or request is sent to a real platform."""

import json
from dataclasses import dataclass, field
from typing import Any

from ingest_support import documents


@dataclass
class Platforms:
    requests: list[tuple[str, dict[str, Any], dict[str, str]]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    updates: list[dict[str, Any]] = field(default_factory=list)
    confirmed_updates: dict[str, set[int]] = field(default_factory=dict)
    faults: dict[str, list[int]] = field(default_factory=dict)
    downloads: int = 0
    file_data: bytes | None = None
    retry_after: int = 17

    def handle(
        self, path: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        payload = (
            json.loads(body)
            if body and "application/json" in headers.get("content-type", "")
            else {}
        )
        self.requests.append((path, payload, headers))
        method = path.rsplit("/", 1)[-1]
        if faults := self.faults.get(method):
            status = faults.pop(0)
            if status >= 400:
                return (
                    status,
                    {"Retry-After": str(self.retry_after)},
                    json.dumps({"parameters": {"retry_after": self.retry_after}}).encode(),
                )
        if path.startswith(("/file/", "/attachments/")) or method == "content":
            self.downloads += 1
            return (
                200,
                {"Content-Type": "application/octet-stream"},
                self.file_data or documents()["paper.pdf"],
            )
        result: Any = True
        if method == "getMe":
            result = {"id": 999, "username": "research_bot", "is_bot": True}
        elif method == "getWebhookInfo":
            result = {"url": ""}
        elif method == "getUpdates":
            # Keep updates available for test inspection, but confirmations remove
            # them from this bot's queue even when the next request omits offset.
            confirmed = self.confirmed_updates.setdefault(path, set())
            if "offset" in payload:
                confirmed.update(
                    u["update_id"] for u in self.updates if u["update_id"] < payload["offset"]
                )
            result = [u for u in self.updates if u["update_id"] not in confirmed][
                : payload.get("limit", 100)
            ]
        elif method == "getFile":
            result = {
                "file_path": "documents/paper.pdf",
                "file_size": len(documents()["paper.pdf"]),
            }
        elif method in {"sendMessage", "editMessageText"}:
            result = {"message_id": payload.get("message_id", len(self.messages) + 1)}
            self.messages.append({"method": method, **payload})
        elif method in {"reply", "push", "outbound", "messages", "answerCallbackQuery"}:
            self.messages.append({"method": method, **payload})
        if path.startswith("/bot"):
            result = {"ok": True, "result": result}
        elif method == "info":
            result = {"displayName": "Research LINE"}
        elif method == "endpoint":
            result = {"active": True}
        elif method == "@me":
            result = {"id": "999", "username": "Research Discord"}
        elif method == "transcriptions":
            result = {
                "text": "臺灣的語音記錄😀𠮷。",
                "segments": [{"text": "臺灣的語音記錄😀𠮷。", "start": 0, "end": 1}],
            }
        elif method == "messages":
            result = {"id": str(len(self.messages))}
        else:
            result = {}
        return 200, {"Content-Type": "application/json"}, json.dumps(result).encode()


def telegram(
    text: str = "",
    identity: int = 1,
    chat: int = 123,
    *,
    group: bool = False,
    attachment: bool = False,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": identity,
        "text": text,
        "chat": {"id": chat, "type": "group" if group else "private", "title": "研究室"},
        "from": {"id": 42, "language_code": "zh-TW"},
    }
    if attachment:
        message.pop("text")
        message.update(
            {
                "caption": text,
                "document": {
                    "file_id": "pdf",
                    "file_name": "paper.pdf",
                    "mime_type": "application/pdf",
                    "file_size": 900,
                },
            }
        )
    return {"update_id": identity, "message": message}
