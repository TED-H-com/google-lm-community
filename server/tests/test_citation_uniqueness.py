"""Ambiguity is counted by the first base character, independently of navigation."""

import random
import time
import unicodedata

import pytest
from test_citation_attribution import capture

from glm.answer import quotes
from glm.answer.quotes import _unique_span, locate


@pytest.mark.parametrize(
    ("text", "quote", "start", "end"),
    [
        ("á\u0327 a\u0301\u0327", "á", 0, 1),
        ("á\u0327 a\u0301\u0327", "a\u0301", 3, 5),
        ("草稿：門檻為 46 a\u0301\u0327\n核准：門檻為46a\u0301\u0327", "門檻為 46 a\u0301", 3, 12),
        ("草稿：門檻為 46 a\u0301\u0327\n核准：門檻為46a\u0301", "門檻為  46  a\u0301", 17, 24),
        ("a a\u0301", "a", 0, 1),
        ("\u0327門 \u0301\u0327 門", "\u0327門", 0, 2),
        ("aaa", "aa", 0, 2),
    ],
)
def test_ambiguous_places_keep_selected_coordinates(
    text: str, quote: str, start: int, end: int
) -> None:
    citation, attribution, warnings = capture(text, [quote], offset=0)
    assert not warnings
    assert (citation.char_start, citation.char_end, citation.quote) == (start, end, text[start:end])
    assert attribution[0]["spans"] == [{"start": start, "end": end, "unique_in_passage": False}]


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("a á", "a"),
        ("c\u0327 ḉ", "c\u0327"),
        ("\u0301a \u0344a", "\u0301a"),
        ("a\u0308 a\u0344", "a\u0308"),
        ("\u0f72a \u0f73a", "\u0f72a"),
        ("a\u0f71 a\u0f73", "a\u0f71"),
        ("\u0301a \u0301\u0327a", "\u0301a"),
        ("門檻 😀 a\u0301\u0327", "門檻 😀 a\u0301"),
        ("  門 檻 😀 á  ", "門檻😀a\u0301"),
        (" á\u0327 ", " á"),
        ("\u0301\u0301門", "\u0301門"),
        ("a\u0327 a\u0301", "a\u0301"),
        ("가 ᄀ", "ᄀ"),
        ("ᄀ\u0301가", "ᄀ"),  # The second starter of 가 cannot be dropped.
        ("á \u0327 áá\u0327", "á \u0327"),  # An accent inside the prior á cannot stand alone.
    ],
)
def test_one_place_is_unique(text: str, quote: str) -> None:
    _, attribution, warnings = capture(text, [quote], offset=0)
    assert not warnings
    assert attribution[0]["spans"][0]["unique_in_passage"]


def test_no_match_is_not_proof_of_uniqueness() -> None:
    assert not _unique_span("門檻", "other", (0, 1))
    assert not _unique_span("\u0301", "\u0301", (0, 1))  # No base can establish a place.


def first_base(text: str) -> int | None:
    for i, char in enumerate(text):
        # U+0F73 itself has class zero, but decomposes entirely into marks.
        if not char.isspace() and not unicodedata.combining(unicodedata.normalize("NFD", char)[0]):
            return i
    return None


def canonical(text: str) -> str:
    # Whitespace separates combining sequences until after canonical ordering.
    return "".join(unicodedata.normalize("NFD", text).split())


def brute_places(text: str, quote: str) -> set[int]:
    needle = canonical(quote)
    places = set()
    for start in range(len(text)):
        for end in range(start + 1, len(text) + 1):
            part = text[start:end]
            if canonical(part) == needle:
                base = first_base(part)
                assert base is not None
                places.add(start + base)
    return places


def test_seeded_uniqueness_against_all_ranges() -> None:
    seed = 20261223
    rng = random.Random(seed)
    marks = "\u0301\u0323\u0327\u0308\u0344\u0345\u0f73"
    alphabets = (
        "abacáḉ" + marks + "가각각門檻 ",
        "aab ",
        "áaḉc" + marks,
        "가각각 " + marks,
        "ＡAｶカ門檻 \u3000\t",
    )
    checked = false_unique = false_ambiguous = 0
    examples = []
    while checked < 25_000:
        alphabet = rng.choice(alphabets)
        text = "".join(rng.choices(alphabet, k=rng.randint(2, 9)))
        start, end = sorted(rng.sample(range(len(text) + 1), 2))
        quote = text[start:end]
        if rng.randrange(4) == 0:
            quote = text
        if rng.randrange(4) == 0:
            # Challenge the same base with an independently marked second copy.
            quote = rng.choice(marks + " ") + rng.choice("acáḉ門") + rng.choice(marks + " ")
            other = rng.choice(marks + " ") + quote[1] + "".join(rng.choices(marks, k=2))
            text = quote + " " + other
        if first_base(quote) is None:
            continue
        if rng.randrange(2):
            quote = unicodedata.normalize(rng.choice(("NFC", "NFD")), quote.replace(" ", ""))
        chosen = locate(text, quote)
        if chosen is None:
            continue
        places = brute_places(text, quote)
        assert places
        unique = _unique_span(text, quote, chosen)
        checked += 1
        false_unique += unique and len(places) > 1
        false_ambiguous += not unique and len(places) == 1
        if unique != (len(places) == 1) and len(examples) < 5:
            examples.append((text, quote, places, unique))
    print(f"{seed=}, {checked=}, {false_unique=}, {false_ambiguous=}")
    assert false_unique == 0, examples
    assert false_ambiguous == 0, examples


@pytest.mark.parametrize(
    ("text", "quote", "expected"),
    [
        ("", "", None),
        ("a", "", None),
        (" ", "\t", None),
        ("", "z", None),
        (" a", " a", (0, 2)),
        ("a ", " a ", (0, 1)),
        ("say abc twice abc", "abc", (4, 7)),
        ("ab\tc abc", "abc", (5, 8)),
        ("ab\tc", "a b c", (0, 4)),
        ("ab\n c", " abc ", (0, 5)),
        ("aaa", "aa", (0, 2)),
        ("aba ba", "aba", (0, 3)),
        ("Aa", "a", (1, 2)),
        ("A", "a", None),
        ("甲　乙😀\n  丙", "甲乙😀丙", (0, 8)),
        ("😀😀門檻", "😀門", (1, 3)),
        ("㍿", "株式会社", None),
        ("草稿：46 分鐘。\n核准：46分鐘。", "46分鐘。", (13, 18)),
        ("本週三", "週四", None),
        ("1 2 3", "123", (0, 5)),
        ("a á", "a", (0, 1)),
        ("á", "a", None),
        ("a\u0301", "á", (0, 2)),
        ("a\u0301 á", "á", (3, 4)),
        ("á a\u0301", "a\u0301", (2, 4)),
        ("á\u0327 a\u0301\u0327", "á", (0, 1)),
        ("á\u0327 a\u0301\u0327", "a\u0301", (3, 5)),
        ("a\u0301\u0327", "á", None),
        ("a\u0301\u0327", "a\u0327", None),
        ("a\u0301\u0327", "a\u0327\u0301", (0, 3)),
        ("a\u0327\u0301  a\u0301 \u0327\u0308", "a\u0301\u0327", (0, 3)),
        ("á \u0327 áá\u0327", "á \u0327", (0, 3)),
        ("ḉ", "c\u0327", None),
        ("c\u0301\u0327", "ḉ", (0, 3)),
        ("\u0344", "\u0301", None),
        ("\u0344", "\u0308\u0301", (0, 1)),
        ("\u0f73門", "\u0f71\u0f72門", (0, 2)),
        ("a\u0301 \u0327a", "\u0327 a", (3, 5)),
        ("a\u0301 \u0327a", "\u0327\u0301a", None),
        ("\u0327門 \u0301\u0327 門", "\u0327門", (0, 2)),
        ("ᄀ\u0301가", "ᄀ", (0, 1)),
        ("가", "ᄀ", None),
        ("가", "ᅡ", None),
        ("각", "가", None),
        ("😀각", "각", (1, 2)),
        ("ᄀ ᅡ", "가", (0, 3)),
        ("각 각", "각", (4, 5)),
        ("Å", "Å", (0, 1)),
        ("e\u0301clair", "écl air", (0, 7)),
        ("कि", "ि", (1, 2)),
        ("a\u0301\u0308", "a\u0308\u0301", None),
        ("１２", "12", None),
    ],
)
def test_locate_at_7e57d47(text: str, quote: str, expected: tuple[int, int] | None) -> None:
    assert locate(text, quote) == expected
    if expected is not None:
        start, end = expected
        citation, attribution, warnings = capture(text, [quote])
        assert not warnings
        assert (citation.char_start, citation.char_end, citation.quote) == (
            9 + start,
            9 + end,
            text[start:end],
        )
        span = attribution[0]["spans"][0]
        assert (span["start"], span["end"]) == (9 + start, 9 + end)


def test_stacked_marks_finish_within_one_second() -> None:
    for size in (2_000, 20_000):
        text = "a\u0301a" + "\u0323" * (size - 3)
        quote = "a\u0301"
        start = time.perf_counter()
        chosen = locate(text, quote)
        assert chosen is not None and chosen == (0, 2)
        assert _unique_span(text, quote, chosen)
        elapsed = time.perf_counter() - start
        print(f"stacked marks {size}: {elapsed * 1000:.3f} ms", flush=True)
    assert elapsed < 1


def test_equivalent_quotes_give_one_canonical_flag() -> None:
    text = "a\u0327\u0301  a\u0301 \u0327\u0308"
    variants = ["a\u0327\u0301", "a\u0301\u0327", "á\u0327"]
    citation, attribution, warnings = capture(text, variants, offset=0)
    assert not warnings
    assert (citation.char_start, citation.char_end, citation.quote) == (0, 3, text[:3])
    assert attribution[0]["spans"] == [{"start": 0, "end": 3, "unique_in_passage": True}]
    for quote in variants:
        assert _unique_span(text, quote, (0, 3))


@pytest.mark.parametrize("flags", [(False, True), (True, False)])
def test_one_disagreement_rules_out_uniqueness(
    flags: tuple[bool, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    decisions = iter(flags)
    monkeypatch.setattr(quotes, "_unique_span", lambda *_: next(decisions))
    _, attribution, warnings = capture("á", ["á", "a\u0301"])
    assert not warnings
    assert attribution[0]["spans"] == [{"start": 9, "end": 10, "unique_in_passage": False}]


def test_overlapping_partial_decompositions_finish_within_one_second() -> None:
    # Each earlier normalized hit ends inside an á. Only the last one is a slice.
    text = "á" * 19_999 + "a"
    quote = "a\u0301" * 250 + "a"
    start = time.perf_counter()
    chosen = locate(text, quote)
    assert chosen is not None and chosen == (19_749, 20_000)
    unique = _unique_span(text, quote, chosen)
    elapsed = time.perf_counter() - start
    print(f"overlapping hits: {elapsed * 1000:.3f} ms")
    assert elapsed < 1
    assert unique
