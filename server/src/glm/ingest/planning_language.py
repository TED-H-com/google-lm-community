"""Source-language planning signals without changing normalized citation text."""

import re
import unicodedata
from collections.abc import Iterator
from itertools import chain

from glm.ingest.chunk import find_tables
from glm.ingest.encoding import han_ratio

MARKER = "planning_mixed_prose_v3"
_CELL_BREAK = re.compile(r"(?<!\\)\|")


def _table_units(text: str) -> Iterator[str]:
    for table in find_tables(text):
        # Analyze recognized data rows only, preserving escaped pipes within a cell.
        for line in text[table.delim_line_end : table.table_end].splitlines():
            for cell in _CELL_BREAK.split(line):
                yield from cell.split("<br>")


def _mixed_prose(text: str) -> bool:
    """Recognize substantial Han and Latin blocks without counting short labels."""
    han_block = latin_block = False
    lines = ((line, False) for line in text.splitlines())
    cells = ((unit, True) for unit in _table_units(text))
    for line, short_sentence in chain(lines, cells):
        han_min = 8 if short_sentence and line.strip().endswith("。") else 12
        if len(line) < han_min:
            continue
        letters = han = latin = 0
        for character in line:
            if not unicodedata.category(character).startswith("L"):
                continue
            letters += 1
            name = unicodedata.name(character, "")
            if (
                name.startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-"))
                or character in "々〻𖿣"
            ):
                han += 1
            elif name.startswith("LATIN "):
                latin += 1
        if letters:
            han_block |= han >= han_min and han * 2 >= letters
            latin_block |= latin >= 24 and latin * 10 >= letters * 9
        if han_block and latin_block:
            return True
    return False


def language_signals(text: str) -> tuple[float | None, bool]:
    ratio = han_ratio(text)
    if ratio is None or 0.10 < ratio < 0.50:
        return ratio, False
    return ratio, _mixed_prose(text)
