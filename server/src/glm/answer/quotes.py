"""Match model-supplied quotes without ever using their strings as stored source text."""

import unicodedata
from collections import deque
from collections.abc import Iterator
from typing import Any


def normalized(text: str) -> tuple[str, list[tuple[int, int]]]:
    # Decompose one source character at a time. Reorder only runs that need
    # it, with a stable sort so even long runs take at most O(n log n).
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    run_start = previous_class = 0
    unordered = False

    def reorder() -> None:
        order = sorted(range(run_start, len(chars)), key=lambda i: unicodedata.combining(chars[i]))
        chars[run_start:] = [chars[i] for i in order]
        spans[run_start:] = [spans[i] for i in order]

    for offset, char in enumerate(text):
        span = (offset, offset + 1)
        for part in unicodedata.normalize("NFD", char):
            cls = unicodedata.combining(part)
            if cls:
                if not previous_class:
                    run_start = len(chars)
                elif previous_class > cls:
                    unordered = True
            elif unordered:
                reorder()
                unordered = False
            previous_class = cls
            # Whitespace still separates combining sequences.
            if not part.isspace():
                chars.append(part)
                spans.append(span)
    if unordered:
        reorder()
    return "".join(chars), spans


def _canonical(text: str) -> str:
    # When no origins are needed, avoid building them for already ordered
    # decompositions. Keep whitespace until the canonical order is settled.
    if not unicodedata.is_normalized("NFD", text):
        text = "".join(unicodedata.normalize("NFD", c) for c in text)
        if not unicodedata.is_normalized("NFD", text):
            return normalized(text)[0]
    return "".join(text.split())


def locate(text: str, quote: str) -> tuple[int, int] | None:
    if not quote.strip():
        return None
    start = text.find(quote)
    if start >= 0:
        return start, start + len(quote)
    return next(_normalized_ranges(text, quote), None)


def _normalized_ranges(text: str, quote: str) -> Iterator[tuple[int, int]]:
    needle = _canonical(quote)
    if not needle:
        return
    haystack, spans = normalized(text)
    if len(needle) > len(haystack):
        return

    # Count normalized units before each source boundary. Restricting NFD to
    # a source slice preserves the relative order of all its units. Thus a
    # match covers exactly that slice iff the slice contributes no extra units.
    counts = [0] * (len(text) + 1)
    ordered = True
    previous = 0
    for start, _ in spans:
        counts[start + 1] += 1
        if start < previous:
            ordered = False
        previous = start
    for i in range(len(text)):
        counts[i + 1] += counts[i]

    if ordered:
        for found in _occurrences(haystack, needle):
            start, end = spans[found][0], spans[found + len(needle) - 1][1]
            if counts[end] - counts[start] == len(needle):
                yield start, end
        return

    # Marks can reorder the origins. Maintain the minimum and maximum of
    # overlapping windows in two monotone queues, visiting each unit once.
    minima: deque[int] = deque()
    maxima: deque[int] = deque()
    stop = 0
    for found in _occurrences(haystack, needle):
        while minima and minima[0] < found:
            minima.popleft()
        while maxima and maxima[0] < found:
            maxima.popleft()
        for i in range(max(stop, found), found + len(needle)):
            while minima and spans[minima[-1]] >= spans[i]:
                minima.pop()
            while maxima and spans[maxima[-1]] <= spans[i]:
                maxima.pop()
            minima.append(i)
            maxima.append(i)
        stop = found + len(needle)
        start, end = spans[minima[0]][0], spans[maxima[0]][1]
        if counts[end] - counts[start] == len(needle):
            yield start, end


def _occurrences(text: str, pattern: str) -> Iterator[int]:
    """Yield overlapping matches in linear time (Knuth–Morris–Pratt)."""
    if not pattern or len(pattern) > len(text):
        return
    # Most callers need just one or two matches. Bound the number of native
    # searches before switching to KMP for potentially dense overlaps.
    start = 0
    for _ in range(2):
        found = text.find(pattern, start)
        if found == -1:
            return
        yield found
        start = found + 1
        if start + len(pattern) > len(text):
            return

    # fallbacks[i] is the length of the longest proper prefix also ending at i.
    fallbacks = [0] * len(pattern)
    matched = 0
    for i in range(1, len(pattern)):
        while matched and pattern[i] != pattern[matched]:
            matched = fallbacks[matched - 1]
        if pattern[i] == pattern[matched]:
            matched += 1
        fallbacks[i] = matched

    matched = 0
    for i in range(start, len(text)):
        char = text[i]
        while matched and char != pattern[matched]:
            matched = fallbacks[matched - 1]
        if char == pattern[matched]:
            matched += 1
            if matched == len(pattern):
                yield i + 1 - matched
                matched = fallbacks[matched - 1]


def _edge_matches(text: str, base: int, marks: str, step: int) -> bool:
    """Can a cut at a source character boundary supply exactly these marks?"""
    i = base
    count = width = 0
    if step == 1:
        # The final character can supply several bases (Hangul) and inseparable
        # marks. Count these even when the quote ends with a bare base.
        units = unicodedata.normalize("NFD", text[base])
        width = sum(not unicodedata.combining(c) for c in units)
        count = len(units) - width

    # Every non-space adds at least one unit, so there is at most one cut
    # worth normalizing. A later mark can sort before one inside that cut.
    while count < len(marks):
        i += step
        if not 0 <= i < len(text):
            return False
        if text[i].isspace():
            continue
        units = unicodedata.normalize("NFD", text[i])
        if not unicodedata.combining(units[0]):
            return False
        count += len(units)

    if count != len(marks):
        return False
    if not marks:
        return True
    if step == -1:
        return normalized(text[i:base])[0] == marks
    return normalized(text[base : i + 1])[0][width:] == marks


def _unique_span(text: str, quote: str, chosen: tuple[int, int]) -> bool:
    """Prove that only the selected first base can carry the quote."""
    a, b = chosen
    source = text[a:b]
    needle, origins = normalized(source)
    if source != quote and _canonical(quote) != needle:
        return False
    bases = [i for i, c in enumerate(needle) if not unicodedata.combining(c)]
    if not bases:
        return False
    # A second first base would omit at least one unit of a whole-passage quote.
    if a == 0 and b == len(text):
        return True
    first, last = bases[0], bases[-1]
    chosen_base = a + origins[first][0]
    haystack, spans = normalized(text)

    # Canonical ordering cannot move marks across a base. Search the entire
    # invariant interior at once, including overlapping occurrences. Only the
    # two boundary runs can differ when normalizing a range in isolation.
    # Each base is visited at most once as each edge, so adjacent mark and
    # whitespace runs are scanned at most once in each direction.
    leading, body, trailing = needle[:first], needle[first : last + 1], needle[last + 1 :]
    seen = False
    for found in _occurrences(haystack, body):
        start = spans[found][0]
        if start == chosen_base:
            seen = True
            continue
        stop = found + len(body)
        end = spans[stop - 1][0]
        # Do not split decompositions containing multiple bases.
        if found and spans[found - 1][0] == start:
            continue
        if (
            stop < len(spans)
            and spans[stop][0] == end
            and not unicodedata.combining(haystack[stop])
        ):
            continue
        if _edge_matches(text, start, leading, -1) and _edge_matches(text, end, trailing, 1):
            return False
    return seen


def verified_ranges(
    text: str,
    marker: int,
    quotes: Any,
    warnings: list[str],
    *,
    matched_spans: list[tuple[int, int, bool]] | None = None,
) -> list[tuple[int, int]]:
    result = []
    if not isinstance(quotes, list):
        if quotes is not None:
            warnings.append("Ignored malformed model quotes")
        return result
    for value in quotes:
        if not isinstance(value, dict) or type(value.get("marker")) is not int:
            warnings.append("Ignored malformed model quote")
            continue
        if value["marker"] != marker:
            continue
        quote = value.get("quote")
        span = locate(text, quote) if isinstance(quote, str) else None
        if span is None:
            warnings.append(f"Ignored unverified quote for marker [{marker}]")
        else:
            result.append(span)
            if matched_spans is not None and isinstance(quote, str):
                matched_spans.append((*span, _unique_span(text, quote, span)))
    return result
