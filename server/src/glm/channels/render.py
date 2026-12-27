"""Deterministic Markdown parsing and platform-safe rendering.

Model and source text never become active platform markup outside AST nodes.
"""

import logging
import re
import secrets
import unicodedata
from collections.abc import Set as AbstractSet
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.common.utils import isMdAsciiPunct, isPunctChar, isWhiteSpace
from markdown_it.rules_inline import StateInline, emphasis
from markdown_it.token import Token

from glm.answer.citations import find_markers
from glm.answer.types import Message
from glm.channels.types import Capabilities
from glm.notes.links import passage_url

logging.getLogger("markdown_it").setLevel(logging.WARNING)

RenderMode = Literal["plain", "telegram", "discord", "normalize"]

_URL_TAIL_RE = re.compile(r"://[^\s<>()\[\]]+")
_URL_FULL_RE = re.compile(r"https?://[^\s<>()\[\]]+")
# Text a parser would take for emphasis and a reader would not: an operator between two ASCII
# letters or digits (2**10, a*b*c) and a name wrapped in double underscores (__init__.py). The
# first is deliberately ASCII only: between two Chinese characters `**` is how bold is written.
_TECH_RE = re.compile(
    r"(?<=[0-9A-Za-z])\*+(?=[0-9A-Za-z])|"
    r"__[A-Za-z0-9_]+__(?:\.[A-Za-z0-9_]+)*"
)
# Left as they are when literal text is escaped: an address would stop working with a backslash
# in it, and a citation marker is never followed by a link target or reference colon.
_SAFE_SPAN_RE = re.compile(r"https?://[^\s<>()\[\]]+|\[\d+\](?![(:])")
_PLAIN_SPAN_RE = re.compile(r"https?://[^\s<>()\[\]]+|\[\d+\]")
_FENCE_BLOCK_RE = re.compile(r"(?m)^(`{3,})([^\n`]*)\n(.*?)(?:^\1[ \t]*$|\Z)", re.DOTALL)
_LINE_START_BLOCK_RE = re.compile(r"(?m)^([ \t]*)(?:(\\[>])|([#+>-])|(\d+)\.(?=[ \t]))")
_INLINE_SPAN_RE = re.compile(
    r"(?<!\\)`[^`\n]+`|"
    r"(?<!\\)\[[^\]\n]+\]\([^\s)]+\)|"
    r"https?://[^\s<>()\[\]]+|"
    r"(?<!\\)\*\*[^\n*]+?\*\*|"
    r"(?<!\\)\*[^\s*][^\n*]*?\*|"
    r"(?<!\\)__[^\n_]+?__|"
    r"(?<!\\)_[^\s_][^\n_]*?_|"
    r"\\?\[\d+\\?\]|"
    r"\\."
)
_CITATION_REF_RE = re.compile(r"(?m)^\[\d+\] [^\n]+(?:\nhttps?://[^\s]+)?")


def _literal_technical(state: StateInline, silent: bool) -> bool:
    pos = state.pos
    src = state.src
    ch = src[pos]
    if ch == ":" and state.pending.lower().endswith(("http", "https")):
        m = _URL_TAIL_RE.match(src, pos)
        if m:
            if not silent:
                state.pending += m.group(0)
            state.pos = m.end()
            return True
    if ch in ("*", "_"):
        m = _TECH_RE.match(src, pos)
        if m:
            if not silent:
                state.pending += m.group(0)
            state.pos = m.end()
            return True
    return False


def _wide(ch: str) -> bool:
    """Han, kana, hangul and the full-width forms written with them."""
    return unicodedata.east_asian_width(ch) in {"W", "F", "H"}


def _punctuation(ch: str) -> bool:
    return isMdAsciiPunct(ord(ch)) or isPunctChar(ch)


def _emphasis(state: StateInline, silent: bool) -> bool:
    """The parser's own emphasis rule, with asterisks read the way Chinese is written.

    CommonMark decides whether `**` may open or close from the characters on both sides, by
    rules made for text with spaces between words: a closing `**` after punctuation must be
    followed by a space or more punctuation. Chinese has no such space, so `**結論：**這個方案`
    and `這是**「重點」**的內容`, which is how a model writes bold in Chinese, keep their
    asterisks. Next to a wide character the missing space is not held against the marker.
    """
    start, known = state.pos, len(state.delimiters)
    if not emphasis.tokenize(state, silent):
        return False
    src = state.src
    if src[start] != "*":
        return True
    before = src[start - 1] if start > 0 else " "
    after = src[state.pos] if state.pos < state.posMax else " "
    opens = not isWhiteSpace(ord(after)) and _punctuation(after) and _wide(before)
    closes = not isWhiteSpace(ord(before)) and _punctuation(before) and _wide(after)
    if opens or closes:
        for delimiter in state.delimiters[known:]:
            delimiter.open = delimiter.open or opens
            delimiter.close = delimiter.close or closes
    return True


_MD = MarkdownIt("commonmark", {"html": False}).enable("table").disable("reference")
_MD.inline.ruler.before("emphasis", "literal_technical", _literal_technical)
_MD.inline.ruler.at("emphasis", _emphasis)


def _clean_fence_info(info: str | None, max_len: int = 32) -> str:
    words = (info or "").split()
    if not words:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9_+#.-]", "", words[0])
    return cleaned[: max(0, max_len)]


def _sanitize_fences(text: str, max_info_len: int = 32) -> str:
    def _replace(m: re.Match[str]) -> str:
        clean_info = _clean_fence_info(m.group(2), max_len=max_info_len)
        body = m.group(3)
        fence = _fence_marker(body)
        if body and not body.endswith("\n"):
            body += "\n"
        return f"{fence}{clean_info}\n{body}{fence}"

    return _FENCE_BLOCK_RE.sub(_replace, text)


def _fence_marker(code: str) -> str:
    # Only a backtick-only line can close a fence; inline backticks are harmless.
    runs = re.findall(r"(?m)^[ \t]{0,3}(`{3,})[ \t]*$", code)
    return "`" * max(3, max(map(len, runs), default=0) + 1)


def _fenced(code: str, info: str) -> str:
    marker = _fence_marker(code)
    return f"{marker}{info}\n{code}\n{marker}"


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
    return width


def _pad_display(
    text: str, width: int, align: str = "left", *, visible_width: int | None = None
) -> str:
    actual = display_width(text) if visible_width is None else visible_width
    pad = max(0, width - actual)
    if align == "right":
        return " " * pad + text
    if align == "center":
        left = pad // 2
        return " " * left + text + " " * (pad - left)
    return text + " " * pad


def _is_safe_http_url(href: str) -> bool:
    try:
        parsed = urlsplit(href)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _escape_line_starts(text: str, *, at_line_start: bool) -> str:
    def _repl(m: re.Match[str]) -> str:
        if m.start() == 0 and not at_line_start:
            return m.group(0)
        indent = m.group(1)
        if m.group(2):
            return f"{indent}{m.group(2)}"
        if m.group(3):
            return f"{indent}\\{m.group(3)}"
        return f"{indent}{m.group(4)}\\."

    return _LINE_START_BLOCK_RE.sub(_repl, text)


def _escape_chunk(chunk: str, *, discord_mode: bool) -> str:
    pattern = r"([\\`*_~>\[\]<>])" if discord_mode else r"([\\`*_~\[\]])"
    escaped = re.sub(pattern, r"\\\1", chunk)
    if discord_mode:
        escaped = escaped.replace("||", r"\|\|")
    return escaped


def _escape_text(
    text: str,
    *,
    discord_mode: bool = False,
    at_line_start: bool = False,
) -> str:
    out: list[str] = []
    last = 0
    for m in _SAFE_SPAN_RE.finditer(text):
        span = m.group(0)
        out.append(_escape_chunk(text[last : m.start()], discord_mode=discord_mode))
        if span.startswith("["):
            out.append(_escape_chunk(span, discord_mode=discord_mode))
        else:
            out.append(span)
        last = m.end()
    out.append(_escape_chunk(text[last:], discord_mode=discord_mode))
    return _escape_line_starts("".join(out), at_line_start=at_line_start)


def escape_markdown(text: str) -> str:
    """Escape untrusted literal text (e.g. a source title) so it cannot act as Markdown."""
    out: list[str] = []
    last = 0
    for m in _URL_FULL_RE.finditer(text):
        out.append(_escape_chunk(text[last : m.start()], discord_mode=True))
        out.append(m.group(0))
        last = m.end()
    out.append(_escape_chunk(text[last:], discord_mode=True))
    return _escape_line_starts("".join(out), at_line_start=True)


class _Buffer:
    def __init__(self, mode: RenderMode) -> None:
        self.mode: RenderMode = mode
        self.chunks: list[str] = []
        self.utf16_pos: int = 0
        self.entities: list[dict[str, Any]] = []

    def append(self, s: str) -> None:
        if not s:
            return
        self.chunks.append(s)
        self.utf16_pos += units(s)

    def endswith(self, suffix: str | tuple[str, ...]) -> bool:
        if not self.chunks:
            return False
        tail = "".join(self.chunks[-3:])
        return tail.endswith(suffix)

    def text(self) -> str:
        return "".join(self.chunks)


def _render_inline(children: list[Token], buf: _Buffer) -> None:
    stack: list[tuple[str, int, dict[str, Any]]] = []
    i = 0
    while i < len(children):
        tok = children[i]
        ttype = tok.type
        if ttype == "text":
            at_line_start = not buf.chunks or buf.endswith(("\n", "> "))
            if buf.mode in {"discord", "normalize"}:
                buf.append(
                    _escape_text(
                        tok.content,
                        discord_mode=buf.mode == "discord",
                        at_line_start=at_line_start,
                    )
                )
            else:
                buf.append(tok.content)
        elif ttype in {"softbreak", "hardbreak"}:
            buf.append("\n")
        elif ttype == "code_inline":
            content = tok.content
            if buf.mode in {"discord", "normalize"}:
                fence = "``" if "`" in content else "`"
                pad = " " if content.startswith("`") or content.endswith("`") else ""
                buf.append(f"{fence}{pad}{content}{pad}{fence}")
            elif buf.mode == "telegram":
                start = buf.utf16_pos
                buf.append(content)
                if buf.utf16_pos > start:
                    buf.entities.append(
                        {"type": "code", "offset": start, "length": buf.utf16_pos - start}
                    )
            else:
                buf.append(content)
        elif ttype == "strong_open":
            if buf.mode in {"discord", "normalize"}:
                buf.append("**")
            stack.append(("bold", buf.utf16_pos, {}))
        elif ttype == "strong_close":
            if buf.mode in {"discord", "normalize"}:
                buf.append("**")
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == "bold":
                    _, start, _ = stack.pop(idx)
                    if buf.mode == "telegram" and buf.utf16_pos > start:
                        buf.entities.append(
                            {"type": "bold", "offset": start, "length": buf.utf16_pos - start}
                        )
                    break
        elif ttype == "em_open":
            if buf.mode in {"discord", "normalize"}:
                buf.append("*")
            stack.append(("italic", buf.utf16_pos, {}))
        elif ttype == "em_close":
            if buf.mode in {"discord", "normalize"}:
                buf.append("*")
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == "italic":
                    _, start, _ = stack.pop(idx)
                    if buf.mode == "telegram" and buf.utf16_pos > start:
                        buf.entities.append(
                            {"type": "italic", "offset": start, "length": buf.utf16_pos - start}
                        )
                    break
        elif ttype == "link_open":
            href = str((tok.attrs or {}).get("href", ""))
            # Collect tokens until matching link_close.
            depth = 1
            j = i + 1
            inner_tokens: list[Token] = []
            while j < len(children):
                if children[j].type == "link_open":
                    depth += 1
                elif children[j].type == "link_close":
                    depth -= 1
                    if depth == 0:
                        break
                inner_tokens.append(children[j])
                j += 1
            inner_plain_buf = _Buffer("plain")
            _render_inline(inner_tokens, inner_plain_buf)
            label = inner_plain_buf.text()
            if _is_safe_http_url(href):
                if buf.mode == "normalize":
                    inner_norm_buf = _Buffer("normalize")
                    _render_inline(inner_tokens, inner_norm_buf)
                    norm_label = inner_norm_buf.text() or href
                    buf.append(f"[{norm_label}]({href})")
                elif buf.mode == "telegram":
                    display = label or href
                    start = buf.utf16_pos
                    buf.append(display)
                    if buf.utf16_pos > start:
                        buf.entities.append(
                            {
                                "type": "text_link",
                                "offset": start,
                                "length": buf.utf16_pos - start,
                                "url": href,
                            }
                        )
                elif buf.mode == "discord":
                    inner_disc_buf = _Buffer("discord")
                    _render_inline(inner_tokens, inner_disc_buf)
                    disc_label = inner_disc_buf.text()
                    if not disc_label or disc_label == href:
                        buf.append(href)
                    else:
                        buf.append(f"{disc_label} ({href})")
                else:
                    if not label or label == href:
                        buf.append(href)
                    else:
                        buf.append(f"{label} ({href})")
            else:
                # Non-HTTP(S) schemes (e.g. tg://, javascript:) never become active links.
                if buf.mode == "discord":
                    esc_label = _escape_text(
                        label,
                        discord_mode=True,
                    )
                    esc_href = _escape_text(
                        href,
                        discord_mode=True,
                    )
                    buf.append(f"\\[{esc_label}\\]({esc_href})")
                elif buf.mode == "normalize":
                    esc_label = _escape_text(
                        label,
                        discord_mode=False,
                    )
                    esc_href = _escape_text(
                        href,
                        discord_mode=False,
                    )
                    buf.append(f"\\[{esc_label}\\]({esc_href})")
                else:
                    buf.append(f"{label} ({href})" if href else label)
            i = j + 1
            continue
        elif ttype == "image":
            src = str((tok.attrs or {}).get("src", ""))
            alt = tok.content or ""
            if _is_safe_http_url(src):
                buf.append(f"{alt} ({src})" if alt and alt != src else src)
            else:
                buf.append(alt)
        else:
            if tok.content:
                buf.append(
                    _escape_text(
                        tok.content,
                        discord_mode=buf.mode == "discord",
                    )
                    if buf.mode in {"discord", "normalize"}
                    else tok.content
                )
        i += 1


def _render_table(
    tokens: list[Token],
    start_idx: int,
    mode: RenderMode,
) -> tuple[str, int]:
    rows: list[list[str]] = []
    aligns: list[str] = []
    cur_row: list[str] = []
    in_thead = False
    i = start_idx + 1
    while i < len(tokens) and tokens[i].type != "table_close":
        tok = tokens[i]
        if tok.type == "thead_open":
            in_thead = True
        elif tok.type == "thead_close":
            in_thead = False
        elif tok.type == "tr_open":
            cur_row = []
        elif tok.type in {"th_open", "td_open"} and in_thead:
            style = str((tok.attrs or {}).get("style", ""))
            align = "right" if "right" in style else ("center" if "center" in style else "left")
            aligns.append(align)
        elif tok.type == "inline":
            cell_buf = _Buffer("plain")
            _render_inline(tok.children or [], cell_buf)
            plain = cell_buf.text().replace("\n", " ").strip()
            cur_row.append(plain)
        elif tok.type == "tr_close":
            rows.append(cur_row)
        i += 1
    if not rows:
        return "", i
    ncols = max((len(r) for r in rows), default=0)
    while len(aligns) < ncols:
        aligns.append("left")
    # Keep column 0 left-aligned so leading spaces never become an indented code block.
    if aligns:
        aligns[0] = "left"
    widths = [
        max((display_width(r[col]) for r in rows if col < len(r)), default=1)
        for col in range(ncols)
    ]
    lines: list[str] = []
    for r in rows:
        padded: list[str] = []
        for col in range(ncols):
            raw_cell = r[col] if col < len(r) else ""
            visible_w = display_width(raw_cell)
            cell_text = (
                _escape_text(
                    raw_cell,
                    discord_mode=mode == "discord",
                    at_line_start=(col == 0),
                )
                if mode in {"discord", "normalize"}
                else raw_cell
            )
            padded.append(
                _pad_display(cell_text, widths[col], aligns[col], visible_width=visible_w)
            )
        lines.append("  |  ".join(padded).rstrip())
    return "\n".join(lines), i


def _render_inline_block(buf: _Buffer, tok: Token) -> None:
    _render_inline(tok.children or [], buf)


def _render_tokens(
    tokens: list[Token],
    mode: RenderMode,
) -> tuple[str, list[dict[str, Any]]]:
    buf = _Buffer(mode)
    list_stack: list[dict[str, Any]] = []
    blockquote_depth = 0
    i = 0

    def start_block() -> None:
        if not buf.chunks:
            return
        if list_stack:
            if not buf.endswith("\n"):
                buf.append("\n")
        else:
            if not buf.endswith("\n\n"):
                buf.append("\n" if buf.endswith("\n") else "\n\n")

    while i < len(tokens):
        tok = tokens[i]
        ttype = tok.type
        if ttype == "heading_open":
            start_block()
            if blockquote_depth:
                buf.append("> " * blockquote_depth)
            if mode in {"discord", "normalize"}:
                buf.append("**")
            h_start = buf.utf16_pos
            if i + 1 < len(tokens) and tokens[i + 1].type == "inline":
                _render_inline_block(buf, tokens[i + 1])
                i += 1
            if mode in {"discord", "normalize"}:
                buf.append("**")
            elif mode == "telegram" and buf.utf16_pos > h_start:
                buf.entities.append(
                    {"type": "bold", "offset": h_start, "length": buf.utf16_pos - h_start}
                )
        elif ttype == "blockquote_open":
            blockquote_depth += 1
        elif ttype == "blockquote_close":
            blockquote_depth = max(0, blockquote_depth - 1)
        elif ttype == "bullet_list_open":
            if not list_stack:
                start_block()
            list_stack.append({"kind": "bullet", "next_num": 1, "started": False, "prefix": ""})
        elif ttype == "ordered_list_open":
            if not list_stack:
                start_block()
            start_num = int((tok.attrs or {}).get("start", 1))
            list_stack.append(
                {"kind": "ordered", "next_num": start_num, "started": False, "prefix": ""}
            )
        elif ttype in {"bullet_list_close", "ordered_list_close"}:
            if list_stack:
                list_stack.pop()
        elif ttype == "list_item_open":
            if list_stack:
                top = list_stack[-1]
                depth = len(list_stack) - 1
                indent = "  " * depth
                if top["kind"] == "bullet":
                    top["prefix"] = f"{indent}- "
                else:
                    top["prefix"] = f"{indent}{top['next_num']}. "
                    top["next_num"] += 1
                top["started"] = False
        elif ttype == "paragraph_open":
            if list_stack:
                if buf.chunks and not buf.endswith("\n"):
                    buf.append("\n")
                top = list_stack[-1]
                if not top["started"]:
                    buf.append(top["prefix"])
                    top["started"] = True
                else:
                    buf.append("  " * len(list_stack))
            else:
                start_block()
                if blockquote_depth:
                    buf.append("> " * blockquote_depth)
        elif ttype == "inline":
            _render_inline_block(buf, tok)
        elif ttype in {"fence", "code_block"}:
            start_block()
            code = tok.content[:-1] if tok.content.endswith("\n") else tok.content
            lang = _clean_fence_info(tok.info)
            if mode in {"discord", "normalize"}:
                buf.append(_fenced(code, lang))
            elif mode == "telegram":
                c_start = buf.utf16_pos
                buf.append(code)
                if buf.utf16_pos > c_start:
                    entity: dict[str, Any] = {
                        "type": "pre",
                        "offset": c_start,
                        "length": buf.utf16_pos - c_start,
                    }
                    if lang:
                        entity["language"] = lang
                    buf.entities.append(entity)
            else:
                buf.append(code)
        elif ttype == "table_open":
            start_block()
            table_str, end_idx = _render_table(tokens, i, mode)
            buf.append(table_str)
            i = end_idx
        elif ttype == "hr":
            start_block()
            buf.append("---")
        i += 1

    buf.entities.sort(key=lambda e: (e["offset"], -e["length"]))
    return buf.text(), buf.entities


def plain(markdown: str) -> str:
    text, _ = _render_tokens(_MD.parse(markdown), "plain")
    return text


def telegram(markdown: str) -> tuple[str, list[dict[str, Any]]]:
    return _render_tokens(_MD.parse(markdown), "telegram")


def _placeholder_nonce() -> str:
    return secrets.token_hex(8)


def _render_markdown(
    markdown: str, mode: Literal["discord", "normalize"], markers: AbstractSet[int] | None
) -> str:
    """Keep raw citation decisions intact while Markdown decodes and rearranges text."""
    spans = find_markers(markdown, valid=markers) if markers is None or markers else []
    if not spans:
        text, _ = _render_tokens(_MD.parse(markdown), mode)
        return text
    # ⟦ ⟧ are punctuation, so emphasis flanking matches a raw `[n]`.
    # The nonce is drawn until the lower-cased message does not hold it.
    # A placeholder is ⟦, that nonce, the span index in decimal, and ⟧.
    nonce = _placeholder_nonce()
    lowered = markdown.lower()
    while nonce in lowered:
        nonce = _placeholder_nonce()
    opening = f"\u27e6{nonce}"
    pieces: list[str] = []
    cursor = 0
    for index, span in enumerate(spans):
        pieces.extend((markdown[cursor : span.start], f"{opening}{index}\u27e7"))
        cursor = span.end
    pieces.append(markdown[cursor:])
    tokens = _MD.parse("".join(pieces))
    pattern = re.compile(re.escape(opening) + r"(\d+)\u27e7")
    encoded_pattern = re.compile(
        re.escape(quote("\u27e6")) + re.escape(nonce) + r"(\d+)%E2%9F%A7",
        re.IGNORECASE,
    )

    def _restore_raw(value: str) -> str:
        return pattern.sub(
            lambda match: (
                spans[int(match.group(1))].raw
                if int(match.group(1)) < len(spans)
                else match.group(0)
            ),
            value,
        )

    def _restore_attr(value: str) -> str:
        restored = encoded_pattern.sub(
            lambda match: (
                _MD.normalizeLink(spans[int(match.group(1))].raw)
                if int(match.group(1)) < len(spans)
                else match.group(0)
            ),
            value,
        )
        return _restore_raw(restored)

    in_table = 0
    for tok in tokens:
        if tok.type == "table_open":
            in_table += 1
        elif tok.type == "table_close":
            in_table = max(0, in_table - 1)
        if tok.attrs:
            for key, val in list(tok.attrs.items()):
                if isinstance(val, str):
                    tok.attrs[key] = _restore_attr(val)
        if tok.info:
            tok.info = _restore_raw(tok.info)
        if tok.type == "inline" and tok.children:
            link_depth = 0
            for child in tok.children:
                if child.attrs:
                    for key, val in list(child.attrs.items()):
                        if isinstance(val, str):
                            child.attrs[key] = _restore_attr(val)
                if child.info:
                    child.info = _restore_raw(child.info)
                if child.type == "link_open":
                    link_depth += 1
                elif child.type == "link_close":
                    link_depth = max(0, link_depth - 1)
                if child.content and (in_table > 0 or link_depth > 0 or child.type != "text"):
                    child.content = _restore_raw(child.content)
        elif tok.content:
            tok.content = _restore_raw(tok.content)

    text, _ = _render_tokens(tokens, mode)
    return _restore_attr(text)


def discord(markdown: str, *, citation_markers: AbstractSet[int] | None = None) -> str:
    return _render_markdown(markdown, "discord", citation_markers)


def normalize_markdown(markdown: str, *, citation_markers: AbstractSet[int] | None = None) -> str:
    return _render_markdown(markdown, "normalize", citation_markers)


def notice(value: dict[str, Any]) -> str:
    sections = []
    if title := value.get("title"):
        sections.append(escape_markdown(title if len(title) <= 300 else title[:299] + "…"))
    if body := value.get("body_markdown"):
        sections.append(normalize_markdown(body))
    if link := value.get("link"):
        sections.append(escape_markdown(link))
    return "\n\n".join(sections)


def _part_cost(value: str, capabilities: Capabilities) -> int:
    if capabilities.markup == "discord":
        return units(discord(value))
    if capabilities.markup == "html":
        return units(telegram(value)[0])
    return units(value)


def _char_upper_cost(ch: str, capabilities: Capabilities) -> int:
    base = units(ch)
    if capabilities.markup == "discord" and ch in "\\`*_~|>[]<>#+-":
        return base + 1
    return base


def _outside_fences(pos: int, fences: list[tuple[int, int]]) -> int:
    for f_start, f_end in fences:
        if f_start < pos < f_end:
            return f_start
    return pos


def _rfind_outside_fences(
    text: str,
    sub: str,
    start: int,
    stop: int,
    fences: list[tuple[int, int]],
) -> int:
    pos = stop
    while pos > start:
        idx = text.rfind(sub, start, pos)
        if idx < 0:
            return -1
        in_fence = False
        for f_start, f_end in fences:
            if f_start < idx < f_end:
                pos = f_start
                in_fence = True
                break
        if not in_fence:
            return idx
    return -1


def _adjust_for_spans(
    pos: int,
    spans: list[tuple[int, int, str]],
    fences: list[tuple[int, int]],
    limit: int,
) -> int:
    pos = _outside_fences(pos, fences)
    for s_start, s_end, _ in spans:
        if s_start < pos < s_end and s_start > 0 and (s_end - s_start) <= limit // 2:
            return _outside_fences(s_start, fences)
    return pos


class AnswerText(str):
    """Keep the formatter's reference block separate for platforms with embeds."""

    body: str
    references: str

    def __new__(cls, body: str, references: str, suggestions: str = "") -> "AnswerText":
        suffix = "\n\n" + suggestions if suggestions else ""
        value = super().__new__(cls, body + "\n\n" + references + suffix)
        value.body = body + suffix
        value.references = references
        return value


def split(text: str, capabilities: Capabilities) -> list[str]:
    """Prefer paragraphs, then line/word boundaries; never cut an astral code point,
    citation marker, inline entity, or fenced code block."""
    if capabilities.markup == "discord" and isinstance(text, AnswerText):
        # Split the body and embeds independently. Attach the first reference
        # block to the last body part, then send any remaining embeds in order.
        parts = split(text.body, capabilities)
        refs = split(text.references, capabilities)
        last = parts.pop() if parts else ""
        parts.append(AnswerText(last, refs[0]))
        parts.extend(AnswerText("", block) for block in refs[1:])
        return parts

    # Other platforms keep the original inline reference and suggestion order.
    text = str(text)
    limit = capabilities.max_length - 16
    max_info_len = min(32, max(0, limit // 8))
    if capabilities.markup == "plain":
        text = plain(text)
        # Preserve whitespace inside literal code as well as ordinary prose.
        parts = []
        while units(text) > limit:
            end, count = 0, 0
            for ch in text:
                count += units(ch)
                if count > limit:
                    break
                end += 1
            cut = text.rfind("\n", end // 2, end)
            if cut < 0:
                cut = text.rfind(" ", end // 2, end)
            cut = cut + 1 if cut >= 0 else end
            if cut <= 0:
                raise ValueError("Message limit cannot hold one code point")
            parts.append(text[:cut])
            text = text[cut:]
        return parts + ([text] if text else [])
    else:
        text = _sanitize_fences(text, max_info_len=max_info_len)
    output: list[str] = []

    while _part_cost(text, capabilities) > limit:
        end, count = 0, 0
        for char in text:
            count += _char_upper_cost(char, capabilities)
            if count > limit:
                break
            end += 1
        end = max(1, end)
        while end > 1 and _part_cost(text[:end], capabilities) > limit:
            end -= 1

        # 1. Check whether `end` lands inside a fenced code block.
        fences = list(_FENCE_BLOCK_RE.finditer(text)) if capabilities.markup != "plain" else []
        fence_handled = False
        for fm in fences:
            if fm.start() < end < fm.end():
                fence_marker = fm.group(1)
                fence_info = _clean_fence_info(fm.group(2), max_len=max_info_len)
                header_end = fm.start() + len(fence_marker) + len(fm.group(2)) + 1
                min_split_end = header_end + len(fence_marker) + 2
                if fm.start() > 0 and (
                    _part_cost(fm.group(0), capabilities) <= limit or end <= min_split_end
                ):
                    cut = fm.start()
                    part = text[:cut].rstrip("\n ")
                    if part:
                        output.append(part)
                        text = text[cut:].lstrip("\n ")
                        fence_handled = True
                        break
                prefix = text[: fm.start()].rstrip("\n ")
                if prefix:
                    output.append(prefix)
                code = fm.group(3).removesuffix("\n")
                while code:
                    # Bound by code points first, then account for actual fence/UTF-16 cost.
                    lo, hi = 1, min(len(code), limit)
                    cut = 0
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        if _part_cost(_fenced(code[:mid], fence_info), capabilities) <= limit:
                            cut, lo = mid, mid + 1
                        else:
                            hi = mid - 1
                    if not cut:
                        raise ValueError("Message limit cannot hold a fenced code point")
                    if cut < len(code):
                        newline = code.rfind("\n", cut // 2, cut)
                        if newline >= 0:
                            cut = newline + 1
                    # The extra newline before the closing fence is syntax. Keep every
                    # original newline in the body, including one at a split boundary.
                    output.append(_fenced(code[:cut], fence_info))
                    code = code[cut:]
                text = text[fm.end() :].lstrip("\n ")
                fence_handled = True
                break
            if fm.start() >= end:
                break
        if fence_handled:
            continue

        fence_ranges = [(fm.start(), fm.end()) for fm in fences if fm.start() < end]

        # 2. Collect inline atomic spans (entities, links, code spans, citation markers) near `end`.
        window = text[: min(len(text), end + 512)]
        span_re = _PLAIN_SPAN_RE if capabilities.markup == "plain" else _INLINE_SPAN_RE
        spans = [
            (m.start(), m.end(), m.group(0))
            for m in span_re.finditer(window)
            if not any(f_start <= m.start() < f_end for f_start, f_end in fence_ranges)
        ]
        spans.extend(
            (m.start(), m.end(), m.group(0))
            for m in _CITATION_REF_RE.finditer(window)
            if not any(f_start <= m.start() < f_end for f_start, f_end in fence_ranges)
        )

        cut = _rfind_outside_fences(text, "\n\n", 0, end, fence_ranges)
        if cut < end // 2:
            nl_cut = _adjust_for_spans(
                _rfind_outside_fences(text, "\n", 0, end, fence_ranges),
                spans,
                fence_ranges,
                limit,
            )
            if nl_cut >= end // 2:
                cut = nl_cut
            else:
                cut = _adjust_for_spans(
                    _rfind_outside_fences(text, " ", 0, end, fence_ranges),
                    spans,
                    fence_ranges,
                    limit,
                )
        if cut < end // 2:
            cut = _adjust_for_spans(end, spans, fence_ranges, limit)
        if cut <= 0:
            cut = _outside_fences(end, fence_ranges) or end

        # 3. If cut still lands inside an oversize emphasis/code span, close and reopen it.
        reopen_prefix = ""
        close_suffix = ""
        if capabilities.markup != "plain":
            for s_start, s_end, s_val in spans:
                if s_start < cut < s_end:
                    for marker in ("**", "__", "*", "_", "`"):
                        if s_val.startswith(marker) and s_val.endswith(marker):
                            close_suffix = marker
                            reopen_prefix = marker
                            break
                    break
        if close_suffix:
            while cut > 1 and _part_cost(text[:cut] + close_suffix, capabilities) > limit:
                cut -= 1

        part = text[:cut] + close_suffix
        output.append(part)
        rest_stripped = text[cut:].lstrip("\n ")
        if reopen_prefix and rest_stripped.startswith(reopen_prefix):
            text = rest_stripped[len(reopen_prefix) :].lstrip("\n ")
        else:
            text = reopen_prefix + rest_stripped

    if text:
        output.append(text)
    return output


def answer(message: Message, slug: str, language: str, public_url: str | None) -> str:
    zh = language == "zh-Hant"
    marker_set = {c.marker for c in message.citations}
    sections = [normalize_markdown(message.content, citation_markers=marker_set)]
    if message.evidence in {"partial", "none"}:
        sections.append(
            ("部分依據" if zh else "Partial evidence")
            if message.evidence == "partial"
            else ("來源中找不到充分依據。" if zh else "Insufficient evidence in sources.")
        )
    refs = []
    if message.citations:
        for citation in message.citations:
            title = escape_markdown(citation.source_title or citation.source_id)
            detail = (
                f"p. {citation.page_from}"
                if citation.page_from
                else escape_markdown(citation.heading_path or "")
            )
            suffix = f" · {detail}" if detail else ""
            if citation.provenance == "derived":
                if citation.approved:
                    suffix += " · 已核可筆記" if zh else " · Approved note"
                else:
                    suffix += " · 衍生" if zh else " · Derived"
            link = ""
            if public_url:
                raw_url = passage_url(
                    slug,
                    citation.source_id,
                    citation.version,
                    citation.char_start,
                    citation.char_end,
                )
                if raw_url.startswith("/"):
                    raw_url = public_url.rstrip("/") + raw_url
                link = f"\n{raw_url}"
            refs.append(f"[{citation.marker}] {title}{suffix}{link}")
    suggestions = "\n".join(
        f"{i}. {escape_markdown(plain(value))}"
        for i, value in enumerate(message.suggestions[:3], 1)
    )
    body = "\n\n".join(sections)
    if refs:
        return AnswerText(body, "\n".join(refs), suggestions)
    return body + ("\n\n" + suggestions if suggestions else "")
