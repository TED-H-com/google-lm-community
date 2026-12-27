"""Exact partitions: headings travel with evidence, structural rows and tokens stay intact."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

from glm.dto import ChunkInput
from glm.embed import estimate_tokens
from glm.ingest.extract import ExtractionError

# Strip trailing whitespace after matching: a lazy capture before \s* causes
# quadratic backtracking for a long internal whitespace run.
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
LIST = re.compile(r"^\s*(?:[-+*]|\d+[.)])[ \t]+")
TABLE_DELIM = re.compile(r"^\s*\|(?:\s*:?-+?:?\s*\|)+(?:\s*:?-+?:?\s*)?$")
SENTENCE = re.compile(r"[。！？；]|[.!?;](?=\s|$)")
CLAUSE = re.compile(r"[，、：]")
CHUNKER = "chunk-v2"
TABLE_HEADER_TOKENS = 120


def _extract_header_text(
    table_header: str | dict[str, Any] | None,
    anchor: dict[str, Any] | None = None,
) -> str | None:
    source = table_header if table_header is not None else anchor
    if isinstance(source, str):
        return source or None
    if isinstance(source, dict):
        if isinstance(source.get("table_header"), dict):
            val = source["table_header"].get("text")
            return val if isinstance(val, str) and val else None
        val = source.get("text")
        return val if isinstance(val, str) and val else None
    return None


def embedding_text(
    text: str,
    title: str | None,
    heading: str | None,
    table_header: str | dict[str, Any] | None = None,
    *,
    anchor: dict[str, Any] | None = None,
    max_input_tokens: int = 512,
    prefix: str = "passage: ",
) -> str:
    context = " > ".join(t for t in (title, heading) if t)
    while context and estimate_tokens(prefix + context + "\n\n") > 60:
        context = context[: max(0, len(context) - max(1, len(context) // 8))]
    header = _extract_header_text(table_header, anchor)
    base_prefix = prefix + (context + "\n\n" if context else "")
    header_budget = min(TABLE_HEADER_TOKENS, max(20, max_input_tokens // 3))
    if not header:
        if estimate_tokens(base_prefix + text) > max_input_tokens:
            lines = text.splitlines(keepends=True)
            if (
                len(lines) >= 3
                and lines[0].lstrip().startswith("|")
                and bool(TABLE_DELIM.match(lines[1].rstrip("\r\n")))
            ):
                rest = "".join(lines[2:])
                if estimate_tokens(base_prefix + rest) <= max_input_tokens:
                    first_line = lines[0].rstrip("\r\n")
                    delim = "\n| --- |\n"
                    while (
                        first_line
                        and estimate_tokens(base_prefix + first_line + delim + rest)
                        > max_input_tokens
                    ):
                        first_line = first_line[
                            : max(0, len(first_line) - max(1, len(first_line) // 8))
                        ]
                    short_text = (first_line + delim + rest) if first_line else rest
                    return context + "\n\n" + short_text if context else short_text
        return context + "\n\n" + text if context else text
    if estimate_tokens(header + "\n") > header_budget:
        first_line = header.splitlines()[0] if "\n" in header else header
        delim = "\n| --- |"
        while first_line and estimate_tokens(first_line + delim + "\n") > header_budget:
            first_line = first_line[: max(0, len(first_line) - max(1, len(first_line) // 8))]
        header = (first_line + delim) if first_line else ""
    if header and estimate_tokens(base_prefix + text) <= max_input_tokens:
        while header and estimate_tokens(base_prefix + header + "\n" + text) > max_input_tokens:
            header = header[: max(0, len(header) - max(1, len(header) // 8))]
    if not header:
        return context + "\n\n" + text if context else text
    body = header + "\n" + text
    return context + "\n\n" + body if context else body


@dataclass
class Section:
    start: int
    content_start: int
    end: int
    path: str | None


@dataclass
class Block:
    start: int
    end: int
    kind: str


@dataclass
class TableSpan:
    line_start: int
    header_start: int
    header_end: int
    delim_line_end: int
    first_row_end: int
    table_end: int
    header_text: str


def find_tables(text: str) -> list[TableSpan]:
    lines_info: list[tuple[int, int, str, bool]] = []
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stop = offset + len(line)
        marker = FENCE.match(line)
        in_fence = bool(fence or marker)
        lines_info.append((offset, stop, line, in_fence))
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        offset = stop

    tables: list[TableSpan] = []
    i = 0
    n = len(lines_info)
    while i < n:
        if i + 1 < n:
            s0, _e0, l0, f0 = lines_info[i]
            s1, e1, l1, f1 = lines_info[i + 1]
            if (
                not f0
                and not f1
                and l0.lstrip().startswith("|")
                and l1.lstrip().startswith("|")
                and bool(TABLE_DELIM.match(l1.rstrip("\r\n")))
            ):
                k = i + 2
                while k < n:
                    _sk, _ek, lk, fk = lines_info[k]
                    if fk or not lk.lstrip().startswith("|"):
                        break
                    if k + 1 < n:
                        _sk1, _ek1, lk1, fk1 = lines_info[k + 1]
                        if (
                            not fk1
                            and lk1.lstrip().startswith("|")
                            and bool(TABLE_DELIM.match(lk1.rstrip("\r\n")))
                        ):
                            break
                    k += 1
                if k > i + 2:
                    hdr_start = s0 + (len(l0) - len(l0.lstrip(" \t")))
                    hdr_end = s1 + len(l1.rstrip(" \t\r\n"))
                    tables.append(
                        TableSpan(
                            line_start=s0,
                            header_start=hdr_start,
                            header_end=hdr_end,
                            delim_line_end=e1,
                            first_row_end=lines_info[i + 2][1],
                            table_end=lines_info[k - 1][1],
                            header_text=text[hdr_start:hdr_end],
                        )
                    )
                i = k
                continue
        i += 1
    return tables


class Partition:
    def __init__(self, text: str, title: str | None, prefix: str, target: int, maximum: int):
        self.text, self.title, self.prefix = text, title, prefix
        self.target, self.maximum = target, maximum
        self.tables = find_tables(text)
        table_starts = {t.line_start for t in self.tables}
        self.sections: list[Section] = []
        self.blocks: list[Block] = []
        self.body: list[tuple[int, int]] = []
        headings: list[tuple[int, str]] = []
        section = Section(0, 0, len(text), None)
        block = Block(0, 0, "paragraph")
        fence: str | None = None
        pending_heading = False
        offset = 0
        for line in text.splitlines(keepends=True):
            stop = offset + len(line)
            marker = FENCE.match(line)
            heading = HEADING.match(line) if fence is None else None
            if heading:
                section.end = offset
                if section.end > section.start:
                    self.sections.append(section)
                level = len(heading[1])
                heading_text = (heading[2].rstrip() or heading[2][:1])[:1000]
                headings = [(n, h) for n, h in headings if n < level] + [(level, heading_text)]
                section = Section(
                    offset, stop, len(text), " > ".join(h for _, h in headings)[:1000]
                )
                if not pending_heading and block.end > block.start:
                    self.blocks.append(block)
                    block = Block(offset, offset, "paragraph")
                pending_heading = True
            elif line.strip():
                self.body.append((offset, stop))
                kind = (
                    "code"
                    if fence or marker
                    else "table"
                    if line.lstrip().startswith("|")
                    else "list"
                    if LIST.match(line)
                    else "paragraph"
                )
                if (
                    not pending_heading
                    and not fence
                    and block.end > block.start
                    and (
                        kind != block.kind
                        or offset in table_starts
                        or text[block.start : block.end].endswith("\n\n")
                    )
                ):
                    self.blocks.append(block)
                    block = Block(offset, offset, kind)
                block.kind = kind if not fence else "code"
                pending_heading = False
            block.end = stop
            if marker:
                if fence is None:
                    fence = marker[1]
                elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                    fence = None
            offset = stop
        self.sections.append(section)
        if pending_heading and self.blocks:
            self.blocks[-1].end = len(text)  # terminal headings accompany preceding evidence
        elif block.end > block.start:
            self.blocks.append(block)
        self.section_starts = [s.start for s in self.sections]
        self.body_starts = [a for a, _ in self.body]
        if not self.body:
            raise ExtractionError(
                "Document contains only headings; add source text below a heading"
            )

    def has_body(self, start: int, end: int) -> bool:
        i = max(0, bisect_right(self.body_starts, start) - 1)
        return any(
            a < end and b > start and self.text[max(a, start) : min(b, end)].strip()
            for a, b in self.body[i : i + 2]
        )

    def heading(self, start: int, end: int) -> str | None:
        scores: dict[str | None, int] = {}
        i = max(0, bisect_right(self.section_starts, start) - 1)
        for section in self.sections[i:]:
            if section.start >= end:
                break
            a, b = max(start, section.content_start), min(end, section.end)
            scores[section.path] = (
                scores.get(section.path, 0) + len(self.text[a:b].strip())
                if a < b
                else scores.get(section.path, 0)
            )
        return max(scores, key=lambda key: scores[key]) if scores else None

    def table_header(self, start: int, end: int) -> dict[str, Any] | None:
        for t in self.tables:
            if t.delim_line_end <= start < t.table_end and end > start:
                return {
                    "char_start": t.header_start,
                    "char_end": t.header_end,
                    "text": t.header_text,
                }
        return None

    def size(self, start: int, end: int) -> int:
        # Bound work on very long paragraphs, including whitespace-only runs.
        if end - start > self.maximum * 12:
            return self.maximum + 1
        base = estimate_tokens(
            self.prefix
            + embedding_text(
                self.text[start:end],
                self.title,
                self.heading(start, end),
                max_input_tokens=self.maximum,
                prefix=self.prefix,
            )
        )
        hdr = self.table_header(start, end)
        if not hdr:
            return base
        with_hdr = estimate_tokens(
            self.prefix
            + embedding_text(
                self.text[start:end],
                self.title,
                self.heading(start, end),
                hdr["text"],
                max_input_tokens=self.maximum,
                prefix=self.prefix,
            )
        )
        return max(base, with_hdr - max(0, self.maximum - self.target))

    def _not_header_only(self, start: int, end: int) -> bool:
        return all(
            not (start < t.first_row_end and t.header_start < end < t.first_row_end)
            for t in self.tables
        )

    def valid(self, start: int, end: int, stop: int) -> bool:
        return (
            self.has_body(start, end)
            and self._not_header_only(start, end)
            and (end == stop or (self.has_body(end, stop) and self._not_header_only(end, stop)))
        )

    def split(self, start: int, stop: int, kind: str) -> int:
        if self.size(start, stop) <= self.target:
            return stop
        lo, hi = start, min(stop, start + self.target * 12)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.size(start, mid) <= self.target:
                lo = mid
            else:
                hi = mid - 1
        # Search the complete text with endpos beyond the candidate, so '.' before
        # a clipped filename suffix is never mistaken for end-of-text punctuation.
        limit = max(start + 1, lo)
        candidates: list[list[int]] = []
        if kind in {"table", "list", "code"}:
            lines = [m.end() for m in re.compile(r"\n").finditer(self.text, start, limit)]
            candidates.append(lines)
            if kind == "table":
                # A row may use the remaining model window beyond the target. Never
                # silently truncate or split a row that cannot fit the hard window,
                # and never emit a passage that consists of a table header alone.
                fits = [
                    p
                    for p in lines
                    if self.valid(start, p, stop) and self.size(start, p) <= self.target
                ]
                if fits:
                    return fits[-1]
                all_lines = [m.end() for m in re.compile(r"\n").finditer(self.text, start, stop)]
                for row_end in all_lines:
                    if not self.has_body(row_end, stop):
                        row_end = stop
                    if self.valid(start, row_end, stop):
                        if self.size(start, row_end) <= self.maximum:
                            return row_end
                        break
                if self.valid(start, stop, stop) and self.size(start, stop) <= self.maximum:
                    return stop
                raise ExtractionError(
                    "A table row exceeds the embedding window; shorten or split the row"
                )
        scan_end = min(len(self.text), limit + 1)
        candidates += [
            [m.end() for m in pattern.finditer(self.text, start, scan_end) if m.end() <= limit]
            for pattern in (SENTENCE, CLAUSE, re.compile(r"\s+"))
        ]
        for group in candidates:
            for end in reversed(group):
                cost = self.size(start, end)
                if self.target / 2 <= cost <= self.target and self.valid(start, end, stop):
                    return end
        # Prefer an underfilled natural boundary over breaking a fitting token.
        for group in reversed(candidates):
            for end in reversed(group):
                if self.valid(start, end, stop) and self.size(start, end) <= self.target:
                    return end
        if not self.has_body(limit, stop) and self.size(start, stop) <= self.maximum:
            return stop  # trailing headings must not become their own passage
        # No natural boundary fits: this individual run exceeds the input budget.
        while limit > start and (
            self.size(start, limit) > self.target or not self.valid(start, limit, stop)
        ):
            limit -= 1
        if limit == start:
            raise ExtractionError("Heading or unbroken input leaves no room for source text")
        return limit

    def ranges(self) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        start, end = 0, 0
        for block in self.blocks:
            # Headings define preferred section boundaries; an empty section has
            # already been attached to the next block during parsing.
            new_section = any(start < s.start <= block.start for s in self.sections)
            if end > start and (
                new_section
                or self.table_header(start, end) is not None
                or self.size(start, block.end) > self.target
            ):
                result.append((start, end))
                start = end
            while self.size(start, block.end) > self.target:
                cut = self.split(start, block.end, block.kind)
                result.append((start, cut))
                start = end = cut
                if cut == block.end:
                    break
            end = block.end
        if end > start:
            result.append((start, end))
        # Prefer a slightly larger passage to evidence stranded in a tiny section.
        # The model window, including context, remains the hard limit.
        i = 0
        while i < len(result):
            a, b = result[i]
            if estimate_tokens(self.text[a:b]) < 40:
                choices = []
                th_curr = self.table_header(a, b)
                if i and self.size(result[i - 1][0], b) <= self.maximum:
                    th_prev = self.table_header(result[i - 1][0], result[i - 1][1])
                    if th_prev is None or th_curr == th_prev:
                        choices.append((0 if th_curr else 1, self.size(result[i - 1][0], b), i - 1))
                if i + 1 < len(result) and self.size(a, result[i + 1][1]) <= self.maximum:
                    th_next = self.table_header(result[i + 1][0], result[i + 1][1])
                    if th_curr is None or th_curr == th_next:
                        choices.append((1, self.size(a, result[i + 1][1]), i))
                if not choices:
                    if i and self.size(result[i - 1][0], b) <= self.maximum:
                        choices.append((2, self.size(result[i - 1][0], b), i - 1))
                    if i + 1 < len(result) and self.size(a, result[i + 1][1]) <= self.maximum:
                        choices.append((2, self.size(a, result[i + 1][1]), i))
                if choices:
                    _, _, left = min(choices)
                    result[left : left + 2] = [(result[left][0], result[left + 1][1])]
                    i = max(0, left - 1)
                    continue
            i += 1
        return result


def chunk_text(
    text: str,
    title: str | None = None,
    structure: dict[str, Any] | None = None,
    *,
    max_input_tokens: int = 512,
    target_tokens: int = 300,
    prefix: str = "passage: ",
) -> list[ChunkInput]:
    if not text.strip():
        raise ExtractionError("Document is empty; no text could be extracted")
    budget = min(target_tokens, max_input_tokens)
    if budget < 80:
        raise ValueError("Embedding window must allow at least 80 tokens")
    partition = Partition(text, title, prefix, budget, max_input_tokens)
    result = []
    for start, end in partition.ranges():
        pages = [
            u["page"]
            for u in (structure or {}).get("units", [])
            if u["char_start"] < end and u["char_end"] > start
        ]
        anchor_dict: dict[str, Any] = {}
        if isinstance((structure or {}).get("anchor"), dict):
            anchor_dict.update((structure or {})["anchor"])
        segs = [
            s
            for s in (structure or {}).get("segments", [])
            if s["char_start"] < end and s["char_end"] > start
        ]
        if segs:
            anchor_dict.setdefault("start_seconds", min(s["start_seconds"] for s in segs))
            anchor_dict.setdefault("end_seconds", max(s["end_seconds"] for s in segs))
        if th := partition.table_header(start, end):
            anchor_dict["table_header"] = th
        result.append(
            ChunkInput(
                text_content=text[start:end],
                char_start=start,
                char_end=end,
                heading_path=partition.heading(start, end),
                page_from=min(pages) if pages else None,
                page_to=max(pages) if pages else None,
                token_estimate=estimate_tokens(text[start:end]),
                anchor=anchor_dict or None,
            )
        )
    return result
