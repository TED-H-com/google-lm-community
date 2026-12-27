"""Portable citation addresses. Ranges always refer to stored version code points."""

import re
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from glm.notes.settings import NotesSettings


def passage_url(slug: str, source_id: str, version: int, start: int, end: int) -> str:
    path = f"/n/{quote(slug, safe='')}/passage?" + urlencode(
        {"source": source_id, "version": version, "start": start, "end": end}
    )
    return NotesSettings().public_url.rstrip("/") + path


def parse_passage(value: str, slug: str) -> dict[str, str | int] | None:
    url = urlsplit(value.replace("\\&", "&"))
    match = re.search(r"/n/([^/]+)/passage$", url.path)
    if url.scheme not in {"", "http", "https"} or not match or unquote(match[1]) != slug:
        return None
    fields = parse_qs(url.query)
    try:
        source = fields["source"][0]
        version, start, end = (int(fields[k][0]) for k in ("version", "start", "end"))
    except (KeyError, ValueError, IndexError):
        return None
    if not source or version < 1 or start < 0 or end <= start:
        return None
    return {"source_id": source, "version": version, "char_start": start, "char_end": end}


def citations(text: str, slug: str) -> list[dict[str, str | int]]:
    found = []
    for match in re.finditer(r"\[[^\]\n]*\]\(([^\s)]+)\)", text):
        value = parse_passage(match[1], slug)
        if value and value not in found:
            found.append(value)
    return found


def label(text: str) -> str:
    return re.sub(r"([\\\[\]`*_])", r"\\\1", text.replace("\n", " "))
