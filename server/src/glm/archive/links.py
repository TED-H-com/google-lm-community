"""Resolve imported notebook URLs at presentation boundaries; stored Markdown is untouched."""

import re
from datetime import datetime
from typing import Any, BinaryIO
from urllib.parse import parse_qs, quote, urlsplit

from markdown_it import MarkdownIt

from glm.db.sql import Connection
from glm.notes.settings import NotesSettings
from glm.store import archive_links as store


def urls(text: str) -> set[str]:
    found: set[str] = set()

    def walk(tokens):
        for token in tokens:
            if token.type in {"link_open", "image"}:
                value = token.attrGet("href" if token.type == "link_open" else "src")
                if value:
                    found.add(value)
            if token.children:
                walk(token.children)

    walk(MarkdownIt().parse(text))
    return found


def candidate(url: str, origins: list[dict[str, Any]], slug: str):
    parsed = urlsplit(url)
    if parsed.scheme not in {"", "http", "https"}:
        return None
    for origin in origins:
        old_slug, base = origin.get("slug"), origin.get("public_url", "")
        if not isinstance(old_slug, str) or not isinstance(base, str):
            continue
        # Relative URLs are local to the exported notebook. Absolute ones must match
        # its recorded public URL exactly, including any deployment path prefix.
        for prefix in ("", base.rstrip("/")):
            if prefix == "" and (parsed.scheme or parsed.netloc):
                continue
            if prefix and not prefix.startswith(("http://", "https://")):
                continue
            for kind, path in (
                ("passage", f"/n/{quote(old_slug, safe='')}/passage"),
                ("attachment", f"/api/v1/notebooks/{quote(old_slug, safe='')}/notes/attachments/"),
            ):
                address = prefix + path
                suffix = url[len(address) :] if url.startswith(address) else None
                if suffix is None:
                    continue
                if kind == "passage":
                    if not suffix.startswith("?"):
                        continue
                    fields = parse_qs(parsed.query)
                    try:
                        ident, version = fields["source"][0], int(fields["version"][0])
                        start, end = int(fields["start"][0]), int(fields["end"][0])
                    except (KeyError, ValueError, IndexError):
                        continue
                    if version < 1 or start < 0 or end <= start:
                        continue
                    new_path = f"/n/{quote(slug, safe='')}/passage" + suffix
                else:
                    ident = suffix.split("?", 1)[0].split("#", 1)[0]
                    if not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", ident):
                        continue
                    version = 0
                    new_path = (
                        f"/api/v1/notebooks/{quote(slug, safe='')}/notes/attachments/" + suffix
                    )
                return (kind, ident, version), NotesSettings().public_url.rstrip("/") + new_path
    return None


async def targets(conn: Connection, text: str, slug: str | None = None) -> dict[str, str]:
    slug = slug or getattr(conn, "_archive_slug", None)
    if not slug:
        return {}
    origins = await store.origins(conn)
    if not origins:
        return {}
    candidates = {url: value for url in urls(text) if (value := candidate(url, origins, slug))}
    allowed = await store.available(conn, {value[0][1] for value in candidates.values()})
    return {url: value[1] for url, value in candidates.items() if value[0] in allowed}


# Preserve code and ordinary prose; change destinations only in the presentation copy.
_DESTINATIONS = re.compile(
    r"(?P<code>^ *(`{3,}|~{3,})[^\n]*\n[\s\S]*?^ *(?:`{3,}|~{3,})[^\n]*$|`+[^`]*`+)"
    r"|(?P<head>!?\[(?:\\.|[^\]\\\n])*\]\(<?|^ {0,3}\[[^\]\n]+\]:\s*<?|<)"
    r"(?P<url>[^\s<>)]*)(?P<tail>>?\)|>?$|>)",
    re.MULTILINE,
)


def project(text: str, resolved: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        if match["code"]:
            return match[0]
        url = match["url"].replace("\\&", "&")
        return match["head"] + resolved.get(url, match["url"]) + match["tail"]

    return _DESTINATIONS.sub(replace, text)


async def markdown(conn: Connection, text: str, slug: str | None = None) -> str:
    return project(text, await targets(conn, text, slug))


async def dav_epoch(conn: Connection) -> int:
    times = []
    for entry in await store.origins(conn):
        try:
            times.append(int(datetime.fromisoformat(entry["imported_at"]).timestamp()))
        except (KeyError, TypeError, ValueError):
            pass
    return max(times, default=0)


async def dav(conn: Connection, path: str, output: BinaryIO, found: dict[str, Any]) -> None:
    if not re.fullmatch(r"[a-fA-F0-9]{32}\.md", path):
        return
    from glm.joplin.format import iso, millis, parse, serialize

    epoch = await dav_epoch(conn)
    if not epoch:
        return
    output.seek(0)
    raw = output.read()
    item = parse(raw)
    if item.type == 1 and not item.unreadable:
        body = await markdown(conn, item.body)
        if body != item.body:
            props = {k: v for k, v in item.props.items() if k not in {"id", "type_"}}
            props["updated_time"] = iso(max(epoch * 1000, millis(props.get("updated_time", ""))))
            data = serialize(item.id, item.type, item.title, body, **props)
            output.seek(0)
            output.write(data)
            output.truncate()
            found["byte_size"] = len(data)
    found["mtime_s"] = max(found["mtime_s"], epoch)
    output.seek(0)
