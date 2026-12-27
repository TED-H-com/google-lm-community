"""Structure enrichment for source content windows (sections and fence state)."""

import re
from typing import Any

FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}+|~{3,}+)([^\r\n]*+)\r?\n?$")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*\r?\n?$")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+)$")
EXTRACTOR_SUFFIX_RE = re.compile(r"(?:\+ocr-v\d+)?$")
EXTRACTOR_VERSION_RE = re.compile(r"-v\d+$")

MARKDOWN_EXTRACTOR_FAMILIES = {
    "markdown",
    "html",
    "docx",
    "pptx",
    "xlsx",
    "epub",
    "csv",
    "tab-separated-values",
}

NON_MARKDOWN_EXTRACTOR_FAMILIES = {
    "plain",
    "text",
    "pdfium",
    "pypdf",
    "vision-ocr",
    "json",
    "xml",
    "yaml",
    "toml",
    "sql",
    "javascript",
}

MARKDOWN_MEDIA_TYPES = {
    "text/markdown",
    "text/html",
    "application/xhtml+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/epub+zip",
    "text/csv",
    "text/tab-separated-values",
}


def normalize_extractor_family(extractor: str | None) -> str:
    if not extractor:
        return ""
    stripped = EXTRACTOR_SUFFIX_RE.sub("", extractor.strip().lower())
    return EXTRACTOR_VERSION_RE.sub("", stripped)


def is_markdown_version(
    extractor: str | None = None,
    raw_media_type: str | None = None,
) -> bool:
    family = normalize_extractor_family(extractor)
    if family in MARKDOWN_EXTRACTOR_FAMILIES:
        return True
    if family in NON_MARKDOWN_EXTRACTOR_FAMILIES:
        return False
    media = (raw_media_type or "").split(";")[0].strip().lower()
    return media in MARKDOWN_MEDIA_TYPES


def enrich_structure(
    text: str,
    start: int,
    structure: dict[str, Any] | None,
    extractor: str | None = None,
    raw_media_type: str | None = None,
    end: int | None = None,
) -> dict[str, Any]:
    result = dict(structure or {})
    total = len(text)
    stop = total if end is None else min(total, max(start, end))
    starts_mid_line = bool(0 < start < total and text[start - 1] != "\n")
    at_line_end = (
        stop >= total
        or text[stop - 1] == "\n"
        or text[stop] == "\n"
        or (text[stop] == "\r" and (stop + 1 >= total or text[stop + 1] == "\n"))
    )
    ends_mid_line = bool(start < stop and not at_line_end)
    result["starts_mid_line"] = starts_mid_line
    result["ends_mid_line"] = ends_mid_line
    markdown = is_markdown_version(extractor, raw_media_type)
    result.setdefault("format", "markdown" if markdown else "plain")
    if not markdown:
        result.setdefault("open_fence", None)
        return result

    sections: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []
    fence: str | None = None
    open_fence_at_start: str | None = None
    offset = 0

    while offset < total:
        nl = text.find("\n", offset)
        line_end = total if nl == -1 else nl + 1
        line = text[offset:line_end]
        if offset == start:
            open_fence_at_start = fence
        if fence is None:
            open_match = FENCE_OPEN_RE.match(line)
            if open_match and not (open_match[1][0] == "`" and "`" in open_match[2]):
                fence = open_match[1]
            else:
                heading = HEADING_RE.match(line)
                if heading:
                    if sections:
                        sections[-1]["char_end"] = offset
                    level = len(heading[1])
                    title = heading[2].strip()
                    stack = [(lvl, h) for lvl, h in stack if lvl < level] + [(level, title[:1000])]
                    sections.append(
                        {
                            "char_start": offset,
                            "char_end": total,
                            "heading": title,
                            "path": " > ".join(h for _, h in stack)[:1000],
                        }
                    )
        else:
            close_match = FENCE_CLOSE_RE.match(line)
            if close_match:
                token = close_match[1]
                if token[0] == fence[0] and len(token) >= len(fence):
                    fence = None
        if offset < start < line_end:
            open_fence_at_start = fence
        offset = line_end

    if start >= total:
        open_fence_at_start = fence

    result.setdefault("sections", sections)
    result["open_fence"] = open_fence_at_start
    return result
