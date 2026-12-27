"""Deterministic citation validation and conservative sentence-level narrowing."""

import logging
import re
from bisect import bisect_right
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from markdown_it import MarkdownIt

from glm.answer.quotes import verified_ranges
from glm.answer.types import Citation, Message
from glm.retrieve.text import terms
from glm.retrieve.types import Hit

logging.getLogger("markdown_it").setLevel(logging.WARNING)

_MD = MarkdownIt("commonmark", {"html": False}).enable("table").disable("reference")

MARKER = re.compile(r"\[(\d{1,9})\]")
UNFINISHED = re.compile(r"\[\d{0,9}$")
SENTENCE = re.compile(r"[^。！？.!?\n]+[。！？.!?]?")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_AUTOLINK = re.compile(r"<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>@]+)>")
_REFERENCE_DEFINITION = re.compile(r"(?m)^ {0,3}\[\d{1,9}\]:[ \t]*\S[^\r\n]*")
_ASCII_PUNCT = frozenset(r"""!"#$%&'()*+,-./:;<=>?@[\]^_`{|}~""")


@dataclass(frozen=True)
class MarkerSpan:
    """One non-code citation marker candidate in Markdown text."""

    start: int
    end: int
    marker: int
    raw: str


def is_marker(marker: int, valid: AbstractSet[int] | int | None) -> bool:
    """One server predicate: `[n]` is a citation only when marker `n` exists."""
    if isinstance(valid, int):
        return 1 <= marker <= valid
    if valid is None:
        return True
    return marker in valid


def _line_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for match in _LINE_BREAK.finditer(text):
        spans.append((pos, match.end()))
        pos = match.end()
    spans.append((pos, len(text)))
    return spans


def _lines_range(
    spans: list[tuple[int, int]], line_map: list[int] | None
) -> tuple[int, int] | None:
    if not line_map or line_map[1] <= line_map[0] or line_map[0] >= len(spans):
        return None
    start = spans[line_map[0]][0]
    end = spans[min(line_map[1] - 1, len(spans) - 1)][1]
    return start, end


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def _in_intervals(
    start: int, end: int, intervals: list[tuple[int, int]], starts: list[int]
) -> bool:
    if not intervals:
        return False
    idx = bisect_right(starts, start)
    if idx > 0 and intervals[idx - 1][1] > start:
        return True
    return idx < len(intervals) and intervals[idx][0] < end


def _closing_fence(line: str, markup: str) -> bool:
    if not markup:
        return False
    stripped = line.rstrip("\r\n")
    indent = len(stripped) - len(stripped.lstrip(" "))
    if indent > 3:
        return False
    body = stripped[indent:]
    fence_char = markup[0]
    count = len(body) - len(body.lstrip(fence_char))
    return count >= len(markup) and not body[count:].strip(" \t")


def _scan_code_span(seg: str, pos: int) -> tuple[int, int] | None:
    end_open = pos
    while end_open < len(seg) and seg[end_open] == "`":
        end_open += 1
    run = end_open - pos
    cursor = end_open
    while cursor < len(seg):
        if seg[cursor] == "`":
            close_end = cursor
            while close_end < len(seg) and seg[close_end] == "`":
                close_end += 1
            if close_end - cursor == run:
                return pos, close_end
            cursor = close_end
        else:
            cursor += 1
    return None


def _match_inline_link(seg: str, start: int) -> tuple[int, int, list[tuple[int, int]]] | None:
    bracket_pos = start + 1 if seg.startswith("![", start) else start
    if bracket_pos >= len(seg) or seg[bracket_pos] != "[":
        return None
    inner_codes: list[tuple[int, int]] = []
    depth = 1
    pos = bracket_pos + 1
    while pos < len(seg) and depth > 0:
        ch = seg[pos]
        if ch == "\\" and pos + 1 < len(seg) and seg[pos + 1] in _ASCII_PUNCT:
            pos += 2
            continue
        if ch == "`":
            span = _scan_code_span(seg, pos)
            if span is not None:
                inner_codes.append(span)
                pos = span[1]
                continue
            while pos < len(seg) and seg[pos] == "`":
                pos += 1
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                break
        pos += 1
    if depth != 0 or pos + 1 >= len(seg) or seg[pos + 1] != "(":
        return None
    cursor = pos + 2
    while cursor < len(seg) and seg[cursor] in " \t":
        cursor += 1
    if cursor < len(seg) and seg[cursor] in "\r\n":
        if seg[cursor : cursor + 2] == "\r\n":
            cursor += 2
        else:
            cursor += 1
        while cursor < len(seg) and seg[cursor] in " \t":
            cursor += 1
    if cursor < len(seg) and seg[cursor] == "<":
        cursor += 1
        while cursor < len(seg):
            ch = seg[cursor]
            if ch == "\\" and cursor + 1 < len(seg) and seg[cursor + 1] in _ASCII_PUNCT:
                cursor += 2
                continue
            if ch in "<\r\n":
                return None
            if ch == ">":
                cursor += 1
                break
            cursor += 1
        else:
            return None
    else:
        paren_depth = 0
        while cursor < len(seg):
            ch = seg[cursor]
            if ch == "\\" and cursor + 1 < len(seg) and seg[cursor + 1] in _ASCII_PUNCT:
                cursor += 2
                continue
            if ch in " \t\r\n" or ord(ch) < 32:
                break
            if ch == "(":
                paren_depth += 1
                if paren_depth > 32:
                    return None
            elif ch == ")":
                if paren_depth == 0:
                    return start, cursor + 1, inner_codes
                paren_depth -= 1
            cursor += 1
    while cursor < len(seg) and seg[cursor] in " \t":
        cursor += 1
    if cursor < len(seg) and seg[cursor] in "\r\n":
        if seg[cursor : cursor + 2] == "\r\n":
            cursor += 2
        else:
            cursor += 1
        while cursor < len(seg) and seg[cursor] in " \t":
            cursor += 1
    if cursor < len(seg) and seg[cursor] in ('"', "'", "("):
        quote = ")" if seg[cursor] == "(" else seg[cursor]
        cursor += 1
        while cursor < len(seg):
            ch = seg[cursor]
            if ch == "\\" and cursor + 1 < len(seg) and seg[cursor + 1] in _ASCII_PUNCT:
                cursor += 2
                continue
            if ch == quote:
                cursor += 1
                break
            cursor += 1
        else:
            return None
        while cursor < len(seg) and seg[cursor] in " \t\r\n":
            cursor += 1
    if cursor < len(seg) and seg[cursor] == ")":
        return start, cursor + 1, inner_codes
    return None


def _scan_inline_block(
    seg: str,
    offset: int,
    code_spans: list[tuple[int, int]],
    skip_spans: list[tuple[int, int]],
    *,
    check_links: bool,
) -> None:
    i = 0
    while i < len(seg):
        ch = seg[i]
        if ch == "\\":
            if i + 1 < len(seg) and seg[i + 1] in _ASCII_PUNCT:
                skip_spans.append((offset + i, offset + i + 2))
                i += 2
                continue
            i += 1
            continue
        if ch == "`":
            span = _scan_code_span(seg, i)
            if span is not None:
                code_spans.append((offset + span[0], offset + span[1]))
                i = span[1]
                continue
            while i < len(seg) and seg[i] == "`":
                i += 1
            continue
        if ch == "<":
            if m := _AUTOLINK.match(seg, i):
                skip_spans.append((offset + m.start(), offset + m.end()))
                i = m.end()
                continue
            i += 1
            continue
        if check_links and (ch == "[" or (ch == "!" and seg.startswith("![", i))):
            if linked := _match_inline_link(seg, i):
                l_start, l_end, inner_codes = linked
                for cs, ce in inner_codes:
                    code_spans.append((offset + cs, offset + ce))
                skip_spans.append((offset + l_start, offset + l_end))
                i = l_end
                continue
        i += 1


def _markdown_regions(
    text: str,
    *,
    prose_fences: AbstractSet[str] = frozenset(),
    skip_tables: bool = False,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """Return merged `(code_spans, block_code_spans, skip_spans)` for `text`."""
    if not text:
        return [], [], []
    spans = _line_spans(text)
    tokens = _MD.parse(text)
    code_spans: list[tuple[int, int]] = []
    block_code_spans: list[tuple[int, int]] = []
    skip_spans: list[tuple[int, int]] = []
    inline_has_link: dict[tuple[int, int], bool] = {}

    for tok in tokens:
        if tok.type == "table_open" and skip_tables:
            if r := _lines_range(spans, tok.map):
                skip_spans.append(r)
        elif tok.type == "code_block":
            if r := _lines_range(spans, tok.map):
                code_spans.append(r)
                block_code_spans.append(r)
        elif tok.type == "fence":
            r = _lines_range(spans, tok.map)
            if r is None or not tok.map:
                continue
            info_words = (tok.info or "").split()
            lang = info_words[0] if info_words else ""
            if lang not in prose_fences:
                code_spans.append(r)
                block_code_spans.append(r)
                continue
            start_line, end_line = tok.map
            last_line = min(end_line - 1, len(spans) - 1)
            has_close = last_line > start_line and _closing_fence(
                text[spans[last_line][0] : spans[last_line][1]], tok.markup
            )
            inner_start = spans[start_line + 1][0] if start_line + 1 < len(spans) else len(text)
            inner_end = spans[last_line][0] if has_close else spans[last_line][1]
            # Fence lines themselves are structural syntax rather than prose.
            skip_spans.append((r[0], inner_start))
            if has_close and inner_end < r[1]:
                skip_spans.append((inner_end, r[1]))
            if inner_start < inner_end:
                inner = text[inner_start:inner_end]
                if lang == "callout":
                    sub_codes, _, sub_skips = _markdown_regions(inner)
                    code_spans.extend((inner_start + a, inner_start + b) for a, b in sub_codes)
                    skip_spans.extend((inner_start + a, inner_start + b) for a, b in sub_skips)
                else:
                    for ls, le in _line_spans(inner):
                        _scan_inline_block(
                            inner[ls:le],
                            inner_start + ls,
                            code_spans,
                            skip_spans,
                            check_links=True,
                        )
        elif tok.type == "inline" and tok.map:
            key = (tok.map[0], tok.map[1])
            has_link = any(c.type in ("link_open", "image") for c in (tok.children or ()))
            inline_has_link[key] = inline_has_link.get(key, False) or has_link

    for (s_line, e_line), has_link in inline_has_link.items():
        if r := _lines_range(spans, [s_line, e_line]):
            _scan_inline_block(
                text[r[0] : r[1]], r[0], code_spans, skip_spans, check_links=has_link
            )

    merged_code = _merge_intervals(code_spans)
    merged_block = _merge_intervals(block_code_spans)
    merged_skip = _merge_intervals([*merged_code, *skip_spans])
    return merged_code, merged_block, merged_skip


def code_ranges(
    text: str, *, prose_fences: AbstractSet[str] = frozenset()
) -> list[tuple[int, int]]:
    """Return sorted, merged character spans in `text` that are code blocks or inline code."""
    merged_code, _, _ = _markdown_regions(text, prose_fences=prose_fences)
    return merged_code


def skip_ranges(
    text: str, *, prose_fences: AbstractSet[str] = frozenset()
) -> list[tuple[int, int]]:
    """Return merged character spans excluded from marker interpretation (code, links, escapes)."""
    _, _, merged_skip = _markdown_regions(text, prose_fences=prose_fences)
    return merged_skip


def strip_unfinished(text: str) -> str:
    """Remove an incomplete trailing `[digits` unless it sits inside code or an escape."""
    match = UNFINISHED.search(text)
    if not match:
        return text
    _, _, merged_skip = _markdown_regions(text)
    starts = [a for a, _ in merged_skip]
    if _in_intervals(match.start(), match.end(), merged_skip, starts):
        return text
    return text[: match.start()]


def find_markers(
    text: str,
    *,
    valid: AbstractSet[int] | int | None = None,
    prose_fences: AbstractSet[str] = frozenset(),
    allow_tables: bool = False,
) -> list[MarkerSpan]:
    """One server function deciding which `[n]` sequences are citation markers."""
    _, _, merged_skip = _markdown_regions(
        text, prose_fences=prose_fences, skip_tables=not allow_tables
    )
    merged_skip = _merge_intervals(
        [*merged_skip, *(match.span() for match in _REFERENCE_DEFINITION.finditer(text))]
    )
    starts = [a for a, _ in merged_skip]
    found: list[MarkerSpan] = []
    for match in MARKER.finditer(text):
        start, end = match.span()
        if _in_intervals(start, end, merged_skip, starts):
            continue
        marker = int(match.group(1))
        if not is_marker(marker, valid):
            continue
        found.append(MarkerSpan(start=start, end=end, marker=marker, raw=match.group(0)))
    return found


def narrow(text: str, claim: str) -> tuple[int, int]:
    words = {w.lower() for w in terms(claim, 200)}
    if len(words) < 2:
        return 0, len(text)
    scored = []
    for match in SENTENCE.finditer(text):
        overlap = len(words & {w.lower() for w in terms(match.group(), 200)})
        scored.append((overlap, match.start(), match.end()))
    if not scored:
        return 0, len(text)
    best = max(scored)
    if best[0] < 2 or best[0] / len(words) < 0.45:
        return 0, len(text)
    # Ties are ambiguous; retain the whole chunk instead of pretending precision.
    if sum(score == best[0] for score, _, _ in scored) > 1:
        return 0, len(text)
    start, end = best[1:]
    # A multi-clause claim may draw on two sentences. Never discard matching
    # support elsewhere in the chunk just because one sentence has more overlap.
    matchable = words & {w.lower() for w in terms(text, 200)}
    if not matchable <= {w.lower() for w in terms(text[start:end], 200)}:
        return 0, len(text)
    while start < end and text[start].isspace():
        start += 1
    return start, end


def _prose_units(
    message: Message, *, markers: AbstractSet[int] | None = None, allow_tables: bool = False
) -> list[tuple[str, set[int]]]:
    text = message.content
    if not text:
        return []
    _, block_codes, _ = _markdown_regions(text)
    valid_markers = set(markers) if markers is not None else {c.marker for c in message.citations}
    valid_spans = (
        find_markers(text, valid=valid_markers, allow_tables=allow_tables) if valid_markers else []
    )

    if block_codes:
        masked_parts: list[str] = []
        cursor = 0
        for start, end in block_codes:
            masked_parts.append(text[cursor:start])
            masked_parts.append("\n" * (end - start))
            cursor = end
        masked_parts.append(text[cursor:])
        masked = "".join(masked_parts)
    else:
        masked = text

    units: list[tuple[str, set[int]]] = []
    prev_end = -1
    span_idx = 0

    for match in SENTENCE.finditer(masked):
        u_start, u_end = match.span()
        while span_idx < len(valid_spans) and valid_spans[span_idx].end <= u_start:
            span_idx += 1

        # Attach trailing markers that immediately follow punctuation on the same line
        # to the sentence before them instead of the next sentence.
        lead_idx = span_idx
        scan_pos = u_start
        attached: set[int] = set()
        if units and prev_end == u_start:
            while lead_idx < len(valid_spans):
                sp = valid_spans[lead_idx]
                gap = masked[scan_pos : sp.start]
                if sp.end <= u_end and not gap.strip(" \t"):
                    attached.add(sp.marker)
                    scan_pos = sp.end
                    lead_idx += 1
                else:
                    break
        if attached:
            prev_text, prev_markers = units[-1]
            units[-1] = (prev_text, prev_markers | attached)
            u_start = scan_pos
            span_idx = lead_idx

        if u_start >= u_end:
            prev_end = u_end
            continue

        unit_markers: set[int] = set()
        clean_parts: list[str] = []
        cursor = u_start
        k = span_idx
        while k < len(valid_spans) and valid_spans[k].start < u_end:
            sp = valid_spans[k]
            if sp.end <= u_end:
                clean_parts.append(masked[cursor : sp.start])
                unit_markers.add(sp.marker)
                cursor = sp.end
            k += 1
        clean_parts.append(masked[cursor:u_end])
        units.append(("".join(clean_parts), unit_markers))
        span_idx = k
        prev_end = u_end
    return units


def judge_evidence(
    message: Message,
    metadata: dict[str, Any],
    chinese: bool,
    *,
    units: list[tuple[str, set[int]]] | None = None,
) -> None:
    """Judge original support with the same rule for Markdown and rendered prose.

    Adapters supply citation-free prose text and its resolved marker set. Only
    validated citations count; headings/layout alone never create evidence.
    """
    message.gap, message.gap_code = None, None
    if units is None:
        units = _prose_units(message)
    cited = {marker for _, markers in units for marker in markers}
    originals = {
        c.marker for c in message.citations if c.provenance == "original" and c.marker in cited
    }
    derived = {
        c.marker for c in message.citations if c.provenance == "derived" and c.marker in cited
    }
    requested = metadata.get("evidence")
    message.evidence = "none"
    derived_only_reason = False
    if originals and requested != "none":
        message.evidence = "partial"
        # Substantive sentences need an original marker. A derived marker on any
        # unit, including a one-term sentence, blocks grounded.
        substantive = [(text, markers) for text, markers in units if len(terms(text)) >= 2]
        derived_marker = any(markers & derived for _, markers in units)
        if requested == "grounded" and substantive and not message.warnings:
            if all(markers & originals for _, markers in substantive) and not derived_marker:
                message.evidence = "grounded"
            elif all(markers & originals for _, markers in substantive) and derived_marker:
                derived_only_reason = True
    if message.evidence != "grounded":
        if derived_only_reason:
            fallback = (
                "回答中有部分內容引用衍生內容，仍須以原始來源為準。"
                if chinese
                else "Part of the answer cites derived content, and the original sources decide."
            )
            fallback_code: Literal["insufficient_evidence", "derived_support"] = "derived_support"
        else:
            fallback = (
                "原始來源不足以支持完整回答。"
                if chinese
                else "Original sources do not support a complete answer."
            )
            fallback_code = "insufficient_evidence"
        gap = metadata.get("gap")
        if isinstance(gap, str) and gap.strip():
            message.gap = gap[:1000]
        else:
            message.gap = fallback
            message.gap_code = fallback_code


def judge_support(
    citations: Sequence[Citation],
) -> Literal["original", "curated", "derived"] | None:
    if not citations:
        return None
    if any(c.provenance == "original" for c in citations):
        return "original"
    if any(c.provenance == "derived" and c.approved for c in citations):
        return "curated"
    return "derived"


def append_support_notice(message: Message, chinese: bool, *, last_paragraph: bool = False) -> None:
    if message.support == "curated":
        notice = (
            "這個回答只有已核可的筆記支持，尚無原始來源佐證。"
            if chinese
            else (
                "This answer is supported only by approved notes, with no original source evidence."
            )
        )
    elif message.support == "derived":
        notice = (
            "這個回答只有衍生內容支持，尚無原始來源佐證。"
            if chinese
            else "This answer has only derived support, with no original source evidence."
        )
    else:
        return
    present = (
        re.split(r"\n[ \t]*\n", message.content.rstrip())[-1].strip() == notice
        if last_paragraph
        else notice in message.content
    )
    if not present:
        message.content = message.content.rstrip("\n") + "\n\n" + notice


def _preserve_leading_code_indent(text: str) -> str:
    """Strip surrounding whitespace unless that would unwrap a leading indented code block."""
    stripped = text.strip()
    body = re.sub(r"\A(?:[ \t]*(?:\r\n|\r|\n))+", "", text).rstrip()
    if body == stripped:
        return stripped
    tokens = _MD.parse(body)
    if any(tok.type == "code_block" and tok.map and tok.map[0] == 0 for tok in tokens):
        return body
    return stripped


class MatchSpan(TypedDict):
    start: int
    end: int
    unique_in_passage: bool


class CitationAttribution(TypedDict):
    marker: int
    mode: Literal["explicit", "heuristic"]
    spans: list[MatchSpan]


def validate(
    message: Message,
    passages: list[Hit],
    metadata: dict[str, Any],
    chinese: bool,
    *,
    complete: bool = True,
    allow_table_markers: bool = False,
    attribution: list[CitationAttribution] | None = None,
) -> list[str]:
    """Resolve markers to citations and judge the evidence of a complete answer.

    With `complete=False` (an answer that was stopped or failed part-way) only the text
    written so far and the citations of its complete, valid markers are kept: an
    unfinished trailing marker is removed, and no evidence verdict, gap, suggestions or
    "missing metadata" warning is produced, because nothing judged a complete answer.
    """
    quote_warnings: list[str] = []
    message.gap, message.gap_code = None, None
    if not complete:
        message.content = strip_unfinished(message.content)
    used: dict[int, dict[int, str]] = {}
    source_text = message.content
    spans = find_markers(source_text, allow_tables=allow_table_markers)
    valid_markers = set(range(1, len(passages) + 1))

    pieces: list[str] = []
    before_pieces: list[str] = []
    cursor = 0
    for span in spans:
        segment = source_text[cursor : span.start]
        pieces.append(segment)
        before_pieces.append(segment)
        if not is_marker(span.marker, valid_markers):
            msg = f"Left invalid citation [{span.marker}] as text"
            message.add_warning("invalid_citation", msg, marker=span.marker)
            pieces.append(span.raw)
            before_pieces.append(span.raw)
        else:
            before = "".join(before_pieces).rstrip()
            parts = list(SENTENCE.finditer(before))
            claim = parts[-1].group() if parts else before
            used.setdefault(span.marker, {})[len(parts)] = claim
            pieces.append(span.raw)
        cursor = span.end
    pieces.append(source_text[cursor:])
    message.content = _preserve_leading_code_indent("".join(pieces))
    # A marker that starts the next line, or sits mid-sentence, belongs to the
    # sentence `_prose_units` attaches it to. One sentence still uses the quote.
    sentences_for: dict[int, list[str]] = {}
    if used:
        for unit_text, unit_markers in _prose_units(
            message, markers=set(used), allow_tables=allow_table_markers
        ):
            for marker in unit_markers:
                if marker in used:
                    sentences_for.setdefault(marker, []).append(unit_text)
    quotes = metadata.get("quotes")
    if quotes is not None and not isinstance(quotes, list):
        quote_warnings.append("Ignored malformed model quotes")
    if isinstance(quotes, list):
        for item in quotes:
            if not isinstance(item, dict) or type(item.get("marker")) is not int:
                quote_warnings.append("Ignored malformed model quote")
            elif item["marker"] not in used:
                quote_warnings.append(f"Ignored quote for unused marker [{item['marker']}]")
    for marker, claims in used.items():
        hit = passages[marker - 1]
        matched_spans: list[tuple[int, int, bool]] = []
        ranges = verified_ranges(
            hit.chunk.text,
            marker,
            metadata.get("quotes"),
            quote_warnings,
            matched_spans=matched_spans if attribution is not None else None,
        )
        if attribution is not None:
            unique_by_span: dict[tuple[int, int], bool] = {}
            for start, end, unique in matched_spans:
                key = (start, end)
                unique_by_span[key] = unique and unique_by_span.get(key, True)
            attribution.append(
                {
                    "marker": marker,
                    "mode": "explicit" if matched_spans else "heuristic",
                    "spans": [
                        {
                            "start": hit.chunk.char_start + start,
                            "end": hit.chunk.char_start + end,
                            "unique_in_passage": unique,
                        }
                        for (start, end), unique in sorted(unique_by_span.items())
                    ],
                }
            )
        full_sentences = sentences_for.get(marker, [])
        if len(full_sentences) > 1:
            ranges.extend(narrow(hit.chunk.text, sentence) for sentence in full_sentences)
        elif not ranges or len(claims) > 1:
            ranges.extend(narrow(hit.chunk.text, claim) for claim in claims.values())
        start, end = min(r[0] for r in ranges), max(r[1] for r in ranges)
        message.citations.append(
            Citation(
                marker=marker,
                notebook=hit._notebook,
                notebook_id=hit._notebook_id,
                chunk_id=hit.chunk.id,
                source_id=hit.source.id,
                source_title=hit.source.title,
                source_kind=hit.source.kind,
                provenance=hit.source.provenance,
                approved=hit.source.approved,
                version=hit.chunk.version,
                char_start=hit.chunk.char_start + start,
                char_end=hit.chunk.char_start + end,
                page_from=hit.chunk.page_from,
                page_to=hit.chunk.page_to,
                heading_path=hit.chunk.heading_path,
                quote=hit.chunk.text[start:end],
            )
        )
    if not complete:
        message.evidence, message.support, message.gap, message.suggestions = None, None, None, []
        return list(dict.fromkeys(quote_warnings))
    judge_evidence(message, metadata, chinese)
    message.support = judge_support(message.citations)
    append_support_notice(message, chinese)
    suggestions = metadata.get("suggestions", [])
    if isinstance(suggestions, list):
        message.suggestions = [s[:400] for s in suggestions if isinstance(s, str) and s.strip()][:3]
    if not metadata:
        msg = "Model did not return valid answer metadata"
        message.add_warning("invalid_metadata", msg)

    return list(dict.fromkeys(quote_warnings))
