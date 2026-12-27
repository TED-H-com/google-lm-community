"""Source title derivation and origin tracking before chunking."""

import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

ORIGIN_RANK: dict[str, int] = {
    "given": 1,
    "document": 2,
    "heading": 3,
    "text": 4,
    "filename": 5,
    "address": 6,
}

JUNK_EXACT = {
    "untitled",
    "untitled document",
    "untitled presentation",
    "untitled spreadsheet",
    "no title",
    "none",
    "null",
    "n/a",
    "default",
    "anonymous",
    "(anonymous)",
    "new document",
    "無標題",
    "未命名",
    "未命名文件",
    "未命名簡報",
    "未命名試算表",
}
JUNK_NUMBERED = re.compile(
    r"^(?:untitled|document|doc|slide|presentation|sheet|book|workbook|page|"
    r"圖表|工作表|投影片|文件)\s*\d*$",
    re.I,
)
JUNK_PREFIX = re.compile(
    r"^(?:microsoft\s+(?:word|powerpoint|excel)\s*[-–—:]|"
    r"powerpoint\s+presentation$|word\s+document$)",
    re.I,
)
BARE_FILENAME = re.compile(
    r"^[^\s/\\]+\.(?:pdf|docx?|pptx?|xlsx?|csv|tsv|txt|md|markdown|"
    r"html?|xhtml|xml|json|epub|zip|tmp|temp|bak|log|rtf|odt|ods|odp)$",
    re.I,
)
TEMP_LOOK = re.compile(
    r"^(?:~\$|tmp[_-]?[a-z0-9._-]+|temp[_-]?[a-z0-9._-]+|"
    r"[0-9a-f]{8,}(?:-[0-9a-f]{4,})+|[0-9a-f]{16,})$",
    re.I,
)
HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+)$")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def _collapse(text: str) -> str:
    return " ".join(text.split()).strip()


def _replace_links(text: str) -> str:
    """Replace the former regex's leftmost links without rescanning failed tails."""
    parts: list[str] = []
    pos = 0
    start = text.find("[")
    while start != -1:
        label_end = text.find("]", start + 1)
        if label_end == -1:
            break
        if label_end > start + 1 and text.startswith("(", label_end + 1):
            url_end = text.find(")", label_end + 2)
            if url_end == -1:
                break
            if url_end > label_end + 2:
                parts.extend((text[pos:start], text[start + 1 : label_end]))
                pos = url_end + 1
                start = text.find("[", pos)
                continue
        start = text.find("[", label_end + 1)
    parts.append(text[pos:])
    return "".join(parts)


def _strip_inline_markdown(text: str) -> str:
    cleaned = _replace_links(text)
    cleaned = re.sub(r"[*_`~]+", "", cleaned)
    return _collapse(cleaned)


def clean_document_title(raw: Any, filename: str | None = None) -> str | None:
    if not isinstance(raw, str):
        return None
    val = _collapse(raw)
    if not val or not any(c.isalpha() for c in val):
        return None
    low = val.lower()
    if low in JUNK_EXACT or JUNK_NUMBERED.match(val) or JUNK_PREFIX.match(val):
        return None
    if BARE_FILENAME.match(val) or TEMP_LOOK.match(val):
        return None
    if filename:
        base = PurePosixPath(filename.replace("\\", "/")).name
        if low in {filename.lower(), base.lower()}:
            return None
    return val[:1000]


def cut_at_boundary(text: str, limit: int = 120) -> str:
    val = _collapse(text)
    if len(val) <= limit:
        return val
    window = val[:limit]
    best_end: int | None = None
    for match in re.finditer(r"[。！？；，：、]|[.!?;:,](?=\s)|\s[—–-]\s", window):
        pos = match.start()
        if pos >= 40:
            token = match.group(0)
            best_end = pos + 1 if token in {".", "!", "?", "。", "！", "？"} else pos
    if best_end is not None:
        return window[:best_end].rstrip(" ,;:-—–，；：、")
    space = window.rfind(" ", 40)
    if space != -1:
        return window[:space].rstrip(" ,;:-—–，；：、")
    return window.rstrip(" ,;:-—–，；：、")


def first_heading(text: str) -> str | None:
    in_fence = False
    for raw_line in text.splitlines():
        if FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.match(raw_line)
        if not match:
            continue
        heading = match.group(1)
        # Trim Markdown's optional closing hashes without regex backtracking
        # through long internal whitespace; retain the old nonempty capture.
        heading = heading.rstrip().rstrip("#").rstrip() or heading[:1]
        candidate = _strip_inline_markdown(heading)
        if clean_document_title(candidate) is not None:
            return cut_at_boundary(candidate, 120)
    return None


def first_text_line(text: str) -> str | None:
    in_fence = False
    for raw_line in text.splitlines():
        if FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("|") or (line.count("|") >= 2 and line.endswith("|")):
            continue
        if re.fullmatch(r"[\s|:-]+", line) or re.fullmatch(r"[-*_]{3,}\s*", line):
            continue
        if line.startswith(("{", "}", "[", "]", "<")):
            continue
        if re.fullmatch(r"https?://\S+", line, re.I):
            continue
        line = re.sub(r"^(?:>\s*)+", "", line).strip()
        candidate = _strip_inline_markdown(line)
        if clean_document_title(candidate) is not None:
            return cut_at_boundary(candidate, 120)
    return None


def clean_filename(filename: str | None) -> str | None:
    if not filename or not isinstance(filename, str):
        return None
    if filename.startswith(("http://", "https://")):
        return None
    name = PurePosixPath(filename.replace("\\", "/")).name
    low = name.lower()
    for compound in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst"):
        if low.endswith(compound) and len(name) > len(compound):
            name = name[: -len(compound)]
            break
    else:
        stem = PurePosixPath(name).stem
        if stem:
            name = stem
    val = _collapse(name)
    if not val or clean_document_title(val) is None:
        return None
    return val[:1000]


def address_title(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    parts = urlsplit(url.strip())
    segments = [_collapse(unquote(s)) for s in parts.path.split("/") if _collapse(unquote(s))]
    if segments:
        last = segments[-1]
        if last:
            return last[:1000]
    host = (parts.hostname or "").strip()
    if host:
        return host[:1000]
    return None


def resolve_title(
    current_title: str | None,
    current_metadata: dict[str, Any],
    extracted_text: str,
    extracted_metadata: dict[str, Any],
    *,
    origin_uri: str | None = None,
    final_url: str | None = None,
) -> tuple[str, str]:
    raw_filename = (
        current_metadata.get("filename")
        if isinstance(current_metadata.get("filename"), str)
        else None
    )
    meta_url = (
        current_metadata.get("final_url")
        if isinstance(current_metadata.get("final_url"), str)
        else None
    )
    url = final_url or meta_url or origin_uri

    doc_title = clean_document_title(extracted_metadata.get("title"), raw_filename)
    heading_title = first_heading(extracted_text)
    text_title = first_text_line(extracted_text)
    file_title = clean_filename(raw_filename)
    addr_title = address_title(url)

    candidates: list[tuple[str | None, str]] = [
        (doc_title, "document"),
        (heading_title, "heading"),
        (text_title, "text"),
        (file_title, "filename"),
        (addr_title, "address"),
    ]
    derived_title: str | None = None
    derived_origin = "text"
    for cand, origin in candidates:
        if cand:
            derived_title, derived_origin = cand, origin
            break
    if not derived_title:
        fallback_lines = [ln.strip() for ln in extracted_text.splitlines() if ln.strip()]
        derived_title = cut_at_boundary(fallback_lines[0], 120) if fallback_lines else "Source"
        derived_origin = "text"

    stored = _collapse(current_title) if isinstance(current_title, str) else ""
    current_origin = current_metadata.get("title_origin")

    if current_origin == "given" and stored:
        return str(current_title)[:1000], "given"

    if current_origin is None and stored:
        derived_values = {c for c, _ in candidates if c}
        if raw_filename:
            derived_values.add(_collapse(raw_filename))
            derived_values.add(_collapse(PurePosixPath(raw_filename.replace("\\", "/")).name))
        raw_doc = extracted_metadata.get("title")
        if isinstance(raw_doc, str) and _collapse(raw_doc):
            derived_values.add(_collapse(raw_doc))
        for raw_u in (origin_uri, final_url, meta_url):
            if isinstance(raw_u, str) and _collapse(raw_u):
                derived_values.add(_collapse(raw_u))
        if stored not in derived_values:
            return str(current_title)[:1000], "given"

    if (
        isinstance(current_origin, str)
        and current_origin in ORIGIN_RANK
        and current_origin != "given"
        and stored
        and ORIGIN_RANK[derived_origin] > ORIGIN_RANK[current_origin]
    ):
        return stored[:1000], current_origin

    return derived_title[:1000], derived_origin
