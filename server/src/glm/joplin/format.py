"""Joplin sync wire format. No Joplin code is used.

Raw bytes are never serialized again for a client PUT. Offsets are Unicode code
points in decoded text, with separate UTF-8 byte offsets for the original body.
"""

import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

ID = re.compile(r"[a-fA-F0-9]{32}\Z")
VIRTUAL = frozenset({"", ".resource", ".sync", ".lock", "locks", "temp"})
NOTE_FIELDS = """id parent_id created_time updated_time is_conflict latitude longitude altitude
 author source_url is_todo todo_due todo_completed source source_application application_data order
 user_created_time user_updated_time encryption_cipher_text encryption_applied markup_language
 is_shared share_id conflict_original_id master_key_id user_data deleted_time is_locked
 extracted_resource_ids""".split()
FOLDER_FIELDS = """id created_time updated_time user_created_time user_updated_time
 encryption_cipher_text encryption_applied parent_id is_shared share_id master_key_id icon
 user_data deleted_time""".split()
RESOURCE_FIELDS = """id mime filename created_time updated_time user_created_time user_updated_time
 file_extension encryption_cipher_text encryption_applied encryption_blob_encrypted size is_shared
 share_id master_key_id user_data blob_updated_time ocr_text ocr_details ocr_status ocr_error
 ocr_driver_id is_locked""".split()


class InvalidItem(ValueError):
    pass


def item_path(path: str) -> bool:
    return "/" not in path and len(path) == 35 and path.endswith(".md")


def safe_path(path: str) -> str:
    # Do not normalize names, case, repeated separators, percent escapes or dot segments.
    if path.endswith("/"):
        path = path[:-1]
    if not path:
        return path
    if (
        len(path.encode()) > 1024
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(
            ord(c) < 32
            or ord(c) == 127
            or 0xD800 <= ord(c) <= 0xDFFF
            or ord(c) in {0xFFFE, 0xFFFF}
            or c in "\\%?#"
            for c in path
        )
        or ("/" in path and path.split("/")[0] not in VIRTUAL)
        or path.count("/") > 1
    ):
        raise ValueError("Invalid WebDAV path")
    return path


def unescape(value: str) -> str:
    return re.sub(r"\\(\\[nr]|[nr])", lambda m: {"n": "\n", "r": "\r"}.get(m[1], m[1]), value)


def escape(value: str) -> str:
    return (
        value.replace("\\n", "\\\\n")
        .replace("\\r", "\\\\r")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


@dataclass
class Item:
    id: str
    type: int
    title: str
    body: str
    props: dict[str, str]
    body_start: int = 0
    body_end: int = 0
    body_byte_start: int = 0
    body_byte_end: int = 0

    def number(self, key: str) -> int:
        try:
            return int(self.props.get(key, "") or 0)
        except ValueError:
            return 0

    def dump(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def unreadable(self) -> bool:
        return bool(self.number("encryption_applied") or self.number("is_locked"))


def parse(data: bytes, filename: str | None = None) -> Item:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidItem("Item must be valid UTF-8") from exc
    lines = text.split("\n")
    props: dict[str, str] = {}
    boundary = len(lines)
    for n in range(len(lines) - 1, -1, -1):
        line = lines[n].strip()
        boundary = n
        if not line:
            break
        if ":" not in line:
            raise InvalidItem("Item property must contain a colon")
        key, value = line.split(":", 1)
        props[key.strip()] = unescape(value.strip())
    else:
        boundary = 0
    if not re.fullmatch(r"[0-9]+", props.get("type_", "")) or int(props["type_"]) <= 0:
        raise InvalidItem("Item requires a positive integer type_")
    ident = props.get("id", "")
    if not ID.fullmatch(ident) or (filename is not None and filename != f"{ident}.md"):
        raise InvalidItem("Item id must be 32 hex characters matching its filename")
    title = unescape(lines[0]) if boundary else ""
    body_start = len(lines[0]) + 2 if boundary > 1 else 0
    # The blank line immediately before properties is the second separator newline.
    body_end = sum(len(line) + 1 for line in lines[:boundary]) - 1 if boundary > 2 else body_start
    body = text[body_start:body_end] if int(props["type_"]) == 1 else ""
    return Item(
        ident,
        int(props["type_"]),
        title,
        body,
        props,
        body_start,
        body_end,
        len(text[:body_start].encode()),
        len(text[:body_end].encode()),
    )


def iso(milliseconds: int) -> str:
    return (
        datetime.fromtimestamp(milliseconds / 1000, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def millis(value: str) -> int:
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, OverflowError):
        return 0


def serialize(ident: str, kind: int, title: str, body: str = "", **properties: Any) -> bytes:
    fields = {1: NOTE_FIELDS, 2: FOLDER_FIELDS, 4: RESOURCE_FIELDS}.get(kind, list(properties))
    defaults: dict[str, Any] = dict.fromkeys(fields, "")
    for key in (
        "is_conflict is_todo todo_due todo_completed order encryption_applied "
        "is_shared deleted_time is_locked encryption_blob_encrypted size "
        "blob_updated_time ocr_status ocr_driver_id"
    ).split():
        if key in defaults:
            defaults[key] = 0
    defaults.update(
        latitude="0.00000000", longitude="0.00000000", altitude="0.0000", markup_language=1
    )
    defaults.update(properties)
    defaults["id"] = ident
    props = "\n".join(f"{key}: {escape(str(defaults.get(key, '')))}" for key in fields)
    if "id" not in fields:
        props = f"id: {ident}\n" + props
    props += f"\ntype_: {kind}"
    parts = [escape(title.replace("\n", " ").replace("\r", " "))] if kind in {1, 2, 4, 5} else []
    if kind == 1 and body:
        parts.append(body)
    parts.append(props)
    data = "\n\n".join(parts).encode()
    parse(data, f"{ident}.md")
    return data
