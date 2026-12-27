"""Database-free checks of the streaming citation filter and the progress messages."""

import random
import sys

import pytest

from glm.answer.citations import find_markers, validate
from glm.answer.types import Message
from glm.dto import DatabaseInfo, now
from glm.mcp.auth import explain
from glm.mcp.progress import Progress
from glm.openai_compat.service import CitationStream
from glm.retrieve.types import Chunk, Hit, SourceRef


def hits(n: int) -> list[Hit]:
    return [
        Hit(
            chunk=Chunk(
                id=f"c{i}",
                source_id="s",
                version=1,
                ordinal=i,
                is_current=True,
                text=f"Passage {i} text.",
                char_start=i * 100,
                char_end=i * 100 + 16,
            ),
            source=SourceRef(id="s", title="Title", kind="text", provenance="original"),
            score=1.0,
            passage_text=f"Passage {i} text.",
        )
        for i in range(1, n + 1)
    ]


def validated(text: str, passages: list[Hit], *, complete: bool = True) -> str:
    message = Message(id="m", thread_id="", role="assistant", status="streaming", created_at=now())
    message.content = text
    validate(message, passages, {}, False, complete=complete)
    return message.content


def test_streamed_text_is_a_prefix_of_the_validated_text():
    rng = random.Random(20261110)
    pieces = [
        "[",
        "]",
        "(",
        ")",
        "://",
        "`",
        "```",
        "    ",
        "\\",
        "1",
        "2",
        "3",
        "9",
        "0",
        "１",
        " ",
        "\n",
        "a",
        "太",
        "😀",
        "𠮷",
        "[12",
        ".",
    ]
    passages = hits(3)
    for _ in range(4000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        stream = CitationStream()
        stream.passages = len(passages)
        sent = ""
        i = 0
        while i < len(text):
            step = rng.randint(1, 6)
            sent += stream.feed(text[i : i + step])
            i += step
        final = validated(text, passages)
        assert final.startswith(sent), (text, sent, final)
        assert sent + stream.rest(final) == final


def test_markers_stream_as_soon_as_they_are_complete():
    stream = CitationStream()
    stream.passages = 2
    assert stream.feed("  Solar panels") == "Solar panels"
    assert stream.feed(" work [") == " work"
    assert stream.feed("1") == ""
    assert stream.feed("]. Bad [7] marker [0") == " [1]. Bad [7] marker"
    assert stream.feed("2]") == " [02]"
    final = validated("  Solar panels work [1]. Bad [7] marker [02]", hits(2))
    assert final == "Solar panels work [1]. Bad [7] marker [02]"
    assert stream.rest(final + "\n\nSources: …") == "\n\nSources: …"


@pytest.mark.parametrize("blank", ["  ", "\t"])
def test_c3c_blank_line_before_indented_code_in_validation(blank):
    raw = f"{blank}\n    arr[1] is an index.\n\nReal fact [1]."
    assert len(find_markers(raw, valid={1})) == 1
    final = validated(raw, hits(1))
    assert final.startswith("    arr[1] is an index.")
    assert len(find_markers(final, valid={1})) == 1


@pytest.mark.parametrize("blank", ["  ", "\t"])
def test_c3c_blank_line_before_indented_code_in_stream(blank):
    raw = f"{blank}\n    arr[1] is an index.\n\nReal fact [1]."
    expected = "    arr[1] is an index.\n\nReal fact [1]."
    for split in range(len(raw) + 1):
        stream = CitationStream()
        stream.passages = 1
        sent = stream.feed(raw[:split]) + stream.feed(raw[split:])
        assert expected.startswith(sent), (split, sent)
        assert sent + stream.rest(expected) == expected


C3E_LINE_SHAPES = (
    "Real [1].",
    "[01]",
    "| [01] |",
    "| `a [01]`[01] |",
    "| --- |",
    "",
    "```",
    "Bad [02].",
)


def _check_stream_text(raw: str, passages: list[Hit]) -> str | None:
    final = validated(raw, passages)
    stream = CitationStream()
    stream.passages = len(passages)
    sent = stream.feed(raw)
    if not final.startswith(sent) or sent + stream.rest(final) != final:
        return f"whole: raw={raw!r} sent={sent!r} final={final!r}"

    for split in range(len(raw) + 1):
        stream = CitationStream()
        stream.passages = len(passages)
        sent = stream.feed(raw[:split])
        if not final.startswith(sent):
            return f"split={split} first: raw={raw!r} sent={sent!r} final={final!r}"
        sent += stream.feed(raw[split:])
        if not final.startswith(sent) or sent + stream.rest(final) != final:
            return f"split={split} second: raw={raw!r} sent={sent!r} final={final!r}"

    stream = CitationStream()
    stream.passages = len(passages)
    sent = ""
    for index, ch in enumerate(raw):
        sent += stream.feed(ch)
        if not final.startswith(sent):
            return f"char={index}: raw={raw!r} sent={sent!r} final={final!r}"
    if sent + stream.rest(final) != final:
        return f"char-rest: raw={raw!r} sent={sent!r} final={final!r}"
    return None


def test_c3e_exhaustive_stream_lines_stay_a_prefix():
    import itertools

    passages = hits(1)
    failures: list[str] = []
    for length in range(1, 5):
        for lines in itertools.product(C3E_LINE_SHAPES, repeat=length):
            raw = "\n".join(lines)
            failure = _check_stream_text(raw, passages)
            if failure is not None:
                failures.append(failure)
    assert not failures, f"{len(failures)} failing texts:\n" + "\n".join(failures)


# Symbols named by C3f: brackets, ASCII digits, a full-width digit, backticks, pipes,
# hyphens, dollars, backslashes, parentheses, spaces, tabs, newlines, letters, CJK,
# and one character outside the Basic Multilingual Plane.
C3F_ALPHABET = (
    "[",
    "]",
    "0",
    "1",
    "2",
    "9",
    "１",
    "`",
    "|",
    "-",
    "$",
    "\\",
    "(",
    ")",
    " ",
    "\t",
    "\n",
    "\r\n",
    "a",
    "Z",
    "太",
    "𠮷",
)
_C3F_OPEN = "prefix `a [01]"
_C3F_ROW = "| `a [01]`[01] |"
_C3F_RULE = "| --- |"
C3F_REVIEW_TEXTS = (
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, "Real [1].", _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, "[01]", _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, "| [01] |", _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "Real [1].")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "[01]")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "| [01] |")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, _C3F_ROW)),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "| --- |")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "```")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "Bad [02].")),
    "\n".join((_C3F_OPEN, _C3F_ROW, _C3F_RULE, "| [01] | [1] |")),
    "\n".join((_C3F_OPEN, "| --- |", _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, "Bad [02].", _C3F_ROW, _C3F_RULE)),
    "\n".join((_C3F_OPEN, "| [01] | [1] |", _C3F_ROW, _C3F_RULE)),
)


def _c3f_texts(count: int, limit: int, rng: random.Random) -> list[str]:
    texts: list[str] = []
    for _ in range(count):
        pieces: list[str] = []
        length = 0
        for _ in range(rng.randint(0, limit)):
            piece = rng.choice(C3F_ALPHABET)
            if length + len(piece) > limit:
                break
            pieces.append(piece)
            length += len(piece)
        texts.append("".join(pieces))
    return texts


def _stream_against(raw: str, final: str, passages: int) -> str | None:
    """What was sent is a prefix of `final`, and together with `rest` it is `final`."""

    def check(sent: str, stream: CitationStream, where: str) -> str | None:
        if final.startswith(sent) and sent + stream.rest(final) == final:
            return None
        return f"{where}: raw={raw!r} sent={sent!r} final={final!r}"

    stream = CitationStream()
    stream.passages = passages
    sent = stream.feed(raw)
    if failure := check(sent, stream, "whole"):
        return failure
    for split in range(len(raw) + 1):
        stream = CitationStream()
        stream.passages = passages
        sent = stream.feed(raw[:split])
        if failure := check(sent, stream, f"split={split} first"):
            return failure
        sent += stream.feed(raw[split:])
        if failure := check(sent, stream, f"split={split} second"):
            return failure
    stream = CitationStream()
    stream.passages = passages
    sent = ""
    for index, ch in enumerate(raw):
        sent += stream.feed(ch)
        if failure := check(sent, stream, f"char={index}"):
            return failure
    return None


def test_c3f_stream_is_a_prefix_of_the_validated_text():
    """Seed 20261114. Sent text stays a prefix of validate, and sent plus rest equals it."""
    rng = random.Random(20261114)
    passages = hits(3)
    texts = _c3f_texts(3000, 200, rng)
    failures = 0
    sample: str | None = None
    for raw in texts:
        failure = _stream_against(raw, validated(raw, passages), len(passages))
        if failure is not None:
            failures += 1
            sample = sample or failure
    review = hits(1)
    review_failures = 0
    for raw in C3F_REVIEW_TEXTS:
        failure = _stream_against(raw, validated(raw, review), len(review))
        if failure is not None:
            review_failures += 1
            sample = sample or failure
    partial_failures = 0
    partial_texts = 0
    for raw in texts[:20]:
        text_failed = False
        for end in range(len(raw) + 1):
            prefix = raw[:end]
            failure = _stream_against(
                prefix, validated(prefix, passages, complete=False), len(passages)
            )
            if failure is not None:
                partial_failures += 1
                text_failed = True
                sample = sample or failure
                break
        if text_failed:
            partial_texts += 1
    assert failures == 0 and review_failures == 0 and partial_failures == 0, (
        f"{failures} of 3000 texts failed, {review_failures} of 16 review texts failed, "
        f"{partial_texts} of 20 unfinished texts failed ({partial_failures} prefixes); "
        f"first: {sample}"
    )


@pytest.mark.parametrize("derived", [False, True])
def test_stream_marker_boundaries_and_unicode_decimal_classes(derived):
    passages = hits(3)
    if derived:
        for hit in passages:
            hit.source.provenance = "derived"
            hit.source.title = None
    texts = [
        "",
        "\t\n\u2003",
        "[[1]]",
        "[[99]]",
        "[1[2]",
        "[1][99][02]",
        "[000000001]",
        "[0000000001]",
        "[1234567890]",
        "[",
        "[01",
        "[²]",
        "\u001c😀𠮷 [1]\u001f",
        "[99]  [1]  [0]",
        "[1] [999999999]  ",
    ]
    # Python's regex \d and str.isdecimal must agree for every Unicode decimal set,
    # including non-BMP digits; superscripts/numeric fractions are not citation digits.
    texts += [f" 😀𠮷 [{chr(cp)}] " for cp in range(sys.maxunicode + 1) if chr(cp).isdecimal()]
    for raw in texts:
        final = validated(raw, passages)
        for split in range(len(raw) + 1):
            stream = CitationStream()
            stream.passages = len(passages)
            sent = stream.feed(raw[:split])
            assert final.startswith(sent), (raw, split, sent, final)
            sent += stream.feed(raw[split:])
            assert final.startswith(sent), (raw, split, sent, final)
            assert sent + stream.rest(final) == final


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_progress_one_per_stage_then_every_few_seconds():
    sent: list[str] = []

    async def send(message: str) -> None:
        sent.append(message)

    clock = Clock()
    progress = Progress(send, chinese=False, interval=5, clock=clock)
    await progress.stage("planning")
    clock.now = 0.5
    await progress.stage("searching")
    await progress.stage("writing")
    for step in range(1, 241):  # 240 deltas over 24 seconds
        clock.now = 0.5 + step * 0.1
        await progress.tick()
    assert sent[:3] == ["Planning the search", "Searching the notebook", "Writing"]
    assert sent[3:] == ["Writing — 5 s", "Writing — 10 s", "Writing — 15 s", "Writing — 20 s"]
    chinese: list[str] = []

    async def collect(message: str) -> None:
        chinese.append(message)

    progress = Progress(collect, chinese=True, interval=5, clock=clock)
    await progress.stage("writing")
    clock.now += 12
    await progress.tick()
    assert chinese == ["正在撰寫", "正在撰寫 — 12 秒"]


def test_unavailable_notebooks_say_what_to_do():
    migrate = explain("local", DatabaseInfo(slug="local", state="needs_migration"), None)
    assert "glm db migrate local" in migrate.reason and migrate.retry_after is None
    fresh = explain("local", DatabaseInfo(slug="local", state="uninitialized"), None)
    assert fresh.state == "uninitialized"
    assert 'glm db init local --title "<title>"' in fresh.reason
    stopped = explain(
        "cloudy",
        DatabaseInfo(slug="cloudy", state="unreachable", cloud_state="STOPPED"),
        None,
    )
    assert stopped.state == "stopped" and "glm cloud start cloudy" in stopped.reason
    down = explain("far", DatabaseInfo(slug="far", state="unreachable"), None)
    assert down.state == "unreachable" and down.retry_after
