"""PDF line-unwrapping using PDFium character and line bounding boxes."""

import ctypes
import io
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from pypdf import PdfReader

MONO_KEYWORDS = (
    "courier",
    "consolas",
    "menlo",
    "monaco",
    "mono",
    "firacode",
    "jetbrains",
    "inconsolata",
    "sourcecode",
    "typewriter",
    "fixed",
)

LIST_START_RE = re.compile(
    r"^\s*(?:"
    r"[•◦▪▫▸▹►▻❖➢➣➤∗∙⋅·]\s*|"
    r"[-*+]\s+|"
    r"\d{1,3}[.)]\s+|"
    r"\(\d{1,3}\)\s*|"
    r"\[\d{1,3}\]\s+|"
    r"[a-zA-Z][.)]\s+|"
    r"\([a-zA-Z]\)\s+|"
    r"[ivxlcdmIVXLCDM]{1,5}[.)]\s+|"
    r"[一二三四五六七八九十]+[、.)）]\s*|"
    r"（[一二三四五六七八九十\d]+）\s*|"
    r"(?:Sample|Item|Record|Entry|Case|Step)\s+\d+[-.]?\d*\s*:"
    r")"
)

SECTION_HEADING_RE = re.compile(
    r"^\s*(?:Section\s+\d+\b|Chapter\s+\d+\b|第[一二三四五六七八九十百千萬\d]+[節章篇部分]\b)"
)

URL_OPEN_RE = re.compile(
    r"(?:^|[\s(\[（<\"'])((?:https?://|ftp://|www\.)[^\s)\]）>\"']*|"
    r"(?:https?:?/?/?|http))$",
    re.I,
)
URL_CONT_RE = re.compile(r"^[A-Za-z0-9/:._~%&?=#+-]+")


def is_cjk_or_punct(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x2E80 <= cp <= 0x2EFF
        or 0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x30FF
        or 0x3100 <= cp <= 0x312F
        or 0x31A0 <= cp <= 0x31BF
        or 0x3200 <= cp <= 0x33FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE30 <= cp <= 0xFE4F
        or 0xFF01 <= cp <= 0xFF60
        or 0xFFE0 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
        or ch in {"“", "”", "‘", "’", "—", "…", "·"}
    )


def join_lines(accumulated: str, curr_text: str) -> str:
    """Join two consecutive lines of the same paragraph according to CJK, URL, and hyphen rules."""
    prev = accumulated.rstrip(" \t")
    curr = curr_text.lstrip(" \t")
    if not prev:
        return curr
    if not curr:
        return prev

    # 1. Soft hyphen at line end -> remove and join directly
    if prev.endswith("\u00ad"):
        return prev[:-1] + curr

    # 2. Continued URL token -> join with no space
    if URL_OPEN_RE.search(prev) and URL_CONT_RE.match(curr):
        return prev + curr

    # An address is a single token; do not insert spaces inside a wrapped domain.
    if re.search(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+$", prev) and re.match(r"[\w.-]+", curr):
        return prev + curr

    # Ordinary hyphens are ambiguous: preserve them for compounds and broken words.
    if prev.endswith("-"):
        return prev + curr

    # 4. En-dash / em-dash / slash at end of line (e.g. page range 9459–\n9474)
    if prev[-1] in {"–", "—", "/"} and (curr[0].isalnum() or is_cjk_or_punct(curr[0])):
        return prev + curr

    # 5. Bracketed citation immediately continuing a line (e.g. Systems + [11][12])
    if curr.startswith("[") and re.match(r"^\[\d+\]", curr):
        return prev + curr

    # 6. CJK character or CJK punctuation on either side -> no space
    if is_cjk_or_punct(prev[-1]) or is_cjk_or_punct(curr[0]):
        return prev + curr

    # 7. Default between Latin words / tokens -> single space
    return prev + " " + curr


@dataclass
class LineBox:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    fsz: float
    is_mono: bool
    is_table_row: bool
    is_list_start: bool
    hgap: float
    first_unit_width: float


def hyphen_reference(data: bytes) -> Callable[[int], str]:
    """Lazily consult the original glyph spelling when PDFium substitutes U+0002."""
    reader: PdfReader | None = None

    def read(index: int) -> str:
        nonlocal reader
        try:
            if reader is None:
                reader = PdfReader(io.BytesIO(data))
            return reader.pages[index].extract_text() or ""
        except Exception:
            return ""  # Ambiguous hyphens are preserved, never guessed from a word list.

    return read


def extract_page_lines(
    page: pdfium.PdfPage, tp: pdfium.PdfTextPage, reference: Callable[[], str] | None = None
) -> str:
    raw = tp.get_text_bounded()
    if not raw.strip():
        return ""
    page_width = float(page.get_width())
    raw_boxes: list[LineBox] = []
    buf = ctypes.create_string_buffer(256)
    flags = ctypes.c_int()
    # Bounded text and PDFium's character array are distinct views: excluded
    # glyphs, generated whitespace and surrogate pairs shift offsets. Align the
    # Unicode scalar view to the actual returned text before looking up geometry.
    glyphs = [
        (i, chr(code))
        for i in range(tp.count_chars())
        if (code := pdfium_c.FPDFText_GetUnicode(tp, i)) and code <= 0x10FFFF
    ]
    positions: dict[int, int] = {}
    for block in SequenceMatcher(
        None, "".join(c for _, c in glyphs), raw, autojunk=False
    ).get_matching_blocks():
        for offset in range(block.size):
            positions[block.b + offset] = glyphs[block.a + offset][0]
    # PDFium replaces both ASCII and soft line-end hyphens with U+0002. Use
    # aligned original text only to distinguish those two glyphs; it never supplies
    # paragraph layout or other characters. If alignment fails, keep the hyphen.
    soft: set[int] = set()
    if "\x02" in raw and reference is not None:
        original = reference()
        left = [
            (i, "-" if c in {"\x02", "\u00ad"} else c) for i, c in enumerate(raw) if not c.isspace()
        ]
        right = [
            (i, "-" if c == "\u00ad" else c) for i, c in enumerate(original) if not c.isspace()
        ]
        matcher = SequenceMatcher(
            None, "".join(c for _, c in left), "".join(c for _, c in right), autojunk=False
        )
        for block in matcher.get_matching_blocks():
            for offset in range(block.size):
                a, b = left[block.a + offset][0], right[block.b + offset][0]
                if raw[a] == "\x02" and original[b] == "\u00ad":
                    soft.add(a)

    for match in re.finditer(r"[^\n\x02]*[\n\x02]?", raw):
        raw_line = match.group(0)
        if not raw_line:
            continue
        pos = match.start()
        clean = (
            "".join(
                ("\u00ad" if pos + i in soft else "-") if c == "\x02" else c
                for i, c in enumerate(raw_line)
            )
            .rstrip("\r\n")
            .rstrip(" \t")
        )
        if not clean.strip():
            continue
        indices = [
            positions[pos + i]
            for i, ch in enumerate(clean)
            if not ch.isspace() and pos + i in positions
        ]
        if not indices:
            # Preserve unmapped text even if a malformed font has no geometry.
            # An isolated line cannot safely be unwrapped.
            raw_boxes.append(LineBox(clean, 0, 0, page_width, 12, 12, True, False, False, 0, 12))
            continue
        boxes = [tp.get_charbox(i, loose=True) for i in indices]
        f_sizes = [float(pdfium_c.FPDFText_GetFontSize(tp, i)) for i in indices]
        fsz = max(f_sizes) if f_sizes else 12.0

        mono_votes = 0
        sample_idxs = [indices[0], indices[len(indices) // 2], indices[-1]]
        for idx in sample_idxs:
            pdfium_c.FPDFText_GetFontInfo(tp, idx, buf, 256, ctypes.byref(flags))
            fname = buf.value.decode("utf-8", errors="ignore").lower()
            if any(k in fname for k in MONO_KEYWORDS):
                mono_votes += 1
        is_mono = mono_votes >= 2

        x0 = min(b[0] for b in boxes)
        y0 = min(b[1] for b in boxes)
        x1 = max(b[2] for b in boxes)
        y1 = max(b[3] for b in boxes)

        max_gap = 0.0
        for a, b in zip(boxes, boxes[1:], strict=False):
            gap = b[0] - a[2]
            if gap > max_gap:
                max_gap = gap

        stripped = clean.strip()
        is_table_row = (
            max_gap >= max(14.5, fsz * 1.05)
            or "\t" in clean
            or (stripped.startswith("|") and stripped.endswith("|"))
            or clean.count("|") >= 2
        )
        is_list_start = bool(LIST_START_RE.match(clean))

        # Compute width of the first unbreakable unit on this line
        unit_chars = 1
        for k, ch in enumerate(stripped):
            if k == 0:
                if is_cjk_or_punct(ch):
                    unit_chars = 1
                    break
                continue
            if ch.isspace() or is_cjk_or_punct(ch):
                break
            unit_chars = k + 1
        unit_boxes = boxes[: min(len(boxes), unit_chars)]
        first_unit_width = (
            max(b[2] for b in unit_boxes) - min(b[0] for b in unit_boxes) if unit_boxes else fsz
        )

        raw_boxes.append(
            LineBox(
                text=clean if is_mono else stripped,
                x0=x0,
                y0=y0,
                x1=x1,
                y1=y1,
                fsz=fsz,
                is_mono=is_mono,
                is_table_row=is_table_row,
                is_list_start=is_list_start,
                hgap=max_gap,
                first_unit_width=first_unit_width,
            )
        )

    if not raw_boxes:
        return ""

    # First pass: merge same-line superscripts/continuations (e.g. [11][12]。 at end of line)
    lines: list[LineBox] = [raw_boxes[0]]
    for curr in raw_boxes[1:]:
        prev = lines[-1]
        if (
            abs(curr.y0 - prev.y0) <= 6.0
            and curr.x0 >= prev.x1 - 4.0
            and curr.x0 <= prev.x1 + 24.0
            and not curr.is_table_row
            and not curr.is_mono
        ):
            was_single_token = " " not in prev.text and not any(
                is_cjk_or_punct(c) for c in prev.text
            )
            prev.text = join_lines(prev.text, curr.text)
            prev.x1 = max(prev.x1, curr.x1)
            prev.y0 = min(prev.y0, curr.y0)
            prev.y1 = max(prev.y1, curr.y1)
            prev.fsz = max(prev.fsz, curr.fsz)
            if was_single_token:
                prev.first_unit_width = prev.x1 - prev.x0
        else:
            lines.append(curr)

    if len(lines) == 1:
        return lines[0].text

    char_weighted_fsz: list[float] = []
    for ln in lines:
        char_weighted_fsz.extend([round(ln.fsz, 1)] * max(1, len(ln.text)))
    body_fsz = statistics.mode(char_weighted_fsz) if char_weighted_fsz else lines[0].fsz

    n = len(lines)
    col_rights: list[float] = [0.0] * n
    base_steps: list[float] = [body_fsz * 1.15] * n

    for i, ln in enumerate(lines):
        band: list[LineBox] = [ln]
        for j in range(max(0, i - 6), min(n, i + 7)):
            other = lines[j]
            if abs(other.fsz - ln.fsz) <= 1.5 and abs(other.x0 - ln.x0) <= 35.0:
                if (ln.x1 <= page_width * 0.56) == (other.x1 <= page_width * 0.56):
                    band.append(other)
        max_x1 = max(b.x1 for b in band)
        near_max = sum(1 for b in band if b.x1 >= max_x1 - 15.0)
        if max_x1 < page_width * 0.68 and near_max < 2 and ln.x0 < page_width * 0.25:
            col_rights[i] = max(max_x1, page_width * 0.75)
        else:
            col_rights[i] = max_x1

        steps: list[float] = []
        for j in range(max(0, i - 6), min(n - 1, i + 6)):
            a, b = lines[j], lines[j + 1]
            dy = a.y0 - b.y0
            if a.fsz * 0.85 <= dy <= a.fsz * 1.55 and abs(a.x0 - ln.x0) <= 35.0:
                steps.append(dy)
        if steps:
            steps.sort()
            base_steps[i] = steps[max(0, (len(steps) - 1) // 4)]
        else:
            base_steps[i] = ln.fsz * 1.12

    out_chunks: list[str] = [lines[0].text]
    in_list = lines[0].is_list_start

    for i in range(1, n):
        prev = lines[i - 1]
        curr = lines[i]
        acc = out_chunks[-1]
        dy = prev.y0 - curr.y0

        # 1. Upward Y jump -> new column or out-of-order heading/caption
        if dy < -4.0:
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = curr.is_list_start
            continue

        # 2. Monospaced / code lines -> never join
        if prev.is_mono or curr.is_mono:
            sep = "\n" if (prev.is_mono and curr.is_mono and dy <= prev.fsz * 1.9) else "\n\n"
            out_chunks.append(sep)
            out_chunks.append(curr.text)
            in_list = False
            continue

        # 3. Headings (larger font size or explicit section heading) -> never join
        prev_heading = prev.fsz > body_fsz * 1.12 or bool(SECTION_HEADING_RE.match(prev.text))
        curr_heading = curr.fsz > body_fsz * 1.12 or bool(SECTION_HEADING_RE.match(curr.text))
        if prev_heading or curr_heading or abs(curr.fsz - prev.fsz) > 1.5:
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = curr.is_list_start
            continue

        # 4. Table rows -> never join two table rows
        if prev.is_table_row and curr.is_table_row:
            sep = "\n" if dy <= prev.fsz * 2.4 else "\n\n"
            out_chunks.append(sep)
            out_chunks.append(curr.text)
            in_list = False
            continue
        if prev.is_table_row != curr.is_table_row:
            url_open = bool(URL_OPEN_RE.search(acc) and URL_CONT_RE.match(curr.text))
            if not (
                prev.is_table_row
                and not curr.is_table_row
                and curr.x0 > prev.x0 + 20.0
                and dy <= base_steps[i - 1] * 1.25
                and (url_open or prev.x1 >= col_rights[i - 1] - 25.0)
            ):
                sep = "\n" if dy <= prev.fsz * 2.0 else "\n\n"
                out_chunks.append(sep)
                out_chunks.append(curr.text)
                in_list = curr.is_list_start
                continue

        # 5. List item start -> never join with previous item
        if curr.is_list_start:
            sep = "\n" if dy <= prev.fsz * 2.2 else "\n\n"
            out_chunks.append(sep)
            out_chunks.append(curr.text)
            in_list = True
            continue

        # 6. Column jump (large horizontal shift)
        if abs(curr.x0 - prev.x0) > 65.0:
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = curr.is_list_start
            continue

        # 7. Check vertical gap (paragraph or list-item break)
        ref_step = min(base_steps[i - 1], base_steps[i])
        if dy > max(ref_step * 1.14, prev.fsz * 1.22):
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = False
            continue

        # 8. Check first-line indentation on curr (unless prev is a list item with hanging indent)
        if not in_list and curr.x0 > prev.x0 + prev.fsz * 0.75:
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = False
            continue

        # 9. Check if prev ended well short of the column right edge
        # (unless the first unbreakable unit of curr was too wide to fit on prev,
        # or a URL or hyphenated word is being continued across the line break)
        col_right = max(col_rights[i - 1], col_rights[i])
        col_width = max(100.0, col_right - min(prev.x0, curr.x0))
        url_continued = bool(URL_OPEN_RE.search(acc) and URL_CONT_RE.match(curr.text))
        word_continued = prev.text.endswith("\u00ad") or bool(
            re.search(r"[A-Za-z0-9]-$", prev.text) and re.match(r"^[A-Za-z0-9]", curr.text)
        )
        margin_slack = max(28.0, col_width * 0.10)
        if (
            not url_continued
            and not word_continued
            and prev.x1 + curr.first_unit_width < col_right - 12.0
            and prev.x1 < col_right - margin_slack
        ):
            out_chunks.append("\n\n")
            out_chunks.append(curr.text)
            in_list = False
            continue

        # Otherwise: curr is a wrapped continuation of prev! Join them!
        out_chunks[-1] = join_lines(acc, curr.text)

    return "".join(out_chunks)
