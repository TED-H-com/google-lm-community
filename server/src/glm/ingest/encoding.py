"""Strict whole-input decoding; encoding detection never normalizes the author's script."""

import codecs
import re
import unicodedata
from email.message import Message

from charset_normalizer import from_bytes


def content_type(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    message = Message()
    message["content-type"] = value
    return message.get_content_type(), message.get_content_charset()


def readable(text: str) -> bool:
    return not any(unicodedata.category(c) == "Cc" and c not in "\n\r\t\f" for c in text)


def decode_text(data: bytes, *, charset: str | None = None, html: bool = False) -> tuple[str, str]:
    choices: list[str] = []
    if html:
        if charset:
            choices.append(charset)
        # HTML encoding declarations use ASCII syntax even in legacy multibyte encodings.
        for tag in re.findall(rb"<meta\b[^>]*>", data[:65536], re.I):
            match = re.search(rb"charset\s*=\s*[\"']?\s*([\w.-]+)", tag, re.I)
            if match:
                choices.append(match[1].decode("ascii"))
    choices += ["utf-8-sig" if data.startswith(codecs.BOM_UTF8) else "utf-8"]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        choices.append("utf-16")
    if not html and charset:
        choices.append(charset)
    for encoding in dict.fromkeys(choices):
        try:
            text = data.decode(encoding, errors="strict")
            if readable(text):
                return text, codecs.lookup(encoding).name
        except (UnicodeError, LookupError):
            pass
    candidate = from_bytes(data).best()
    if candidate is not None:
        # Do not use a sampled/replacement-decoded result. Verify every original byte.
        text = data.decode(candidate.encoding, errors="strict")
        if readable(text):
            return text, codecs.lookup(candidate.encoding).name
    raise ValueError("Input is binary or its text encoding could not be determined")


def han_ratio(text: str) -> float | None:
    letters, han = 0, 0
    for character in text:
        if not unicodedata.category(character).startswith("L"):
            continue
        letters += 1
        if (
            unicodedata.name(character, "").startswith(
                ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
            )
            or character in "々〻𖿣"
        ):
            han += 1
    return round(han / letters, 2) if letters else None
