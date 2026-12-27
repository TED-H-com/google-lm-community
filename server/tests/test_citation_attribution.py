import json

from glm.answer.citations import CitationAttribution
from glm.answer.kinds import CitedMarkdown
from glm.answer.service import Prepared
from glm.answer.types import Citation, Message, MessageRequest
from glm.dto import now
from glm.llm.profiles import Profile
from glm.retrieve.types import Chunk, Hit, SourceRef


def capture(
    text: str, quotes: list[str], *, offset: int = 9
) -> tuple[Citation, list[CitationAttribution], list[str]]:

    hit = Hit(
        chunk=Chunk(
            id="chunk",
            source_id="source",
            version=2,
            ordinal=0,
            is_current=True,
            text=text,
            char_start=offset,
            char_end=offset + len(text),
        ),
        source=SourceRef(id="source", title="測試", kind="note", provenance="original"),
        score=1,
        passage_text=text,
    )
    prepared = Prepared(
        slug="fixture",
        thread_id="",
        request=MessageRequest(content="什麼時候？"),
        profile_name="fixture",
        profile=Profile(provider="fake", model="fake"),
        notebook_settings={},
    )
    composer = CitedMarkdown(prepared)
    composer.payload([hit])
    metadata = {"evidence": "grounded", "quotes": [{"marker": 1, "quote": q} for q in quotes]}
    trailer = json.dumps(metadata, ensure_ascii=False)
    stream = f"請參閱來源。[1]\n<glm-meta>{trailer}</glm-meta>"
    content = composer.feed(stream) + composer.flush()
    answer = Message(
        id="answer",
        thread_id="thread",
        role="assistant",
        status="completed",
        content=content,
        created_at=now(),
    )
    warnings = composer.finish(answer)
    return answer.citations[0], composer.citation_attribution, warnings


def test_explicit_spans_do_not_fill_the_navigation_envelope() -> None:
    first, middle, last = "週三開始審閱😀。", "週五僅供演練。", "最後匯出 PDF。"
    text = "\n".join([first, middle, last])
    cite, attribution, warnings = capture(text, [first, last, first])
    assert not warnings
    assert (cite.char_start, cite.char_end, cite.quote) == (9, 9 + len(text), text)
    start_last = 9 + text.index(last)
    assert attribution == [
        {
            "marker": 1,
            "mode": "explicit",
            "spans": [
                {"start": 9, "end": 9 + len(first), "unique_in_passage": True},
                {"start": start_last, "end": 9 + len(text), "unique_in_passage": True},
            ],
        }
    ]
    gold = (9 + text.index(middle), 9 + text.index(middle) + len(middle))
    assert not any(
        max(span["start"], gold[0]) < min(span["end"], gold[1]) for span in attribution[0]["spans"]
    )


def test_ambiguity_does_not_change_navigation_and_heuristic_has_no_explicit_spans() -> None:
    text = "😀草稿：門檻為 46 分鐘。\n核准：門檻為46分鐘。"
    quote = "門檻為 46 分鐘。"
    cite, attribution, warnings = capture(text, [quote], offset=0)
    assert not warnings
    assert cite.char_start == text.index(quote) and cite.quote == quote
    assert not attribution[0]["spans"][0]["unique_in_passage"]
    _, unique, warnings = capture(text, ["核准：門檻為 46 分鐘。"], offset=0)
    assert not warnings and unique[0]["spans"][0]["unique_in_passage"]
    heuristic, attribution, warnings = capture(text, [], offset=0)
    assert not warnings and heuristic.quote
    expected: list[CitationAttribution] = [{"marker": 1, "mode": "heuristic", "spans": []}]
    assert attribution == expected


def test_repeated_literal_followed_by_reordered_marks_is_ambiguous() -> None:
    # The cedilla sorts before the acute in NFD of the full passage, but each
    # literal prefix remains a valid click target in the source.
    prefix = "a\u0301"
    word = prefix + "\u0327"
    cite, attribution, warnings = capture(f"{word} {word}", [prefix], offset=0)
    assert not warnings
    assert cite.quote == prefix
    assert attribution[0]["spans"] == [{"start": 0, "end": len(prefix), "unique_in_passage": False}]
