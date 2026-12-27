"""Independent quote and continuation regressions; no provider or database substitutes."""

import json
from typing import Any

import pytest

from glm.studio.registry import check_unit_figures, kinds, verify_unit
from glm.studio.service import _compute_plan_estimate, _narrow_artifact_citations, merge_units
from glm.studio.types import Parameters


@pytest.mark.parametrize("passages", [None, {}, {1: "Revenue rose. 營收成長。"}])
@pytest.mark.parametrize("text", ["rose", "成長"])
def test_verification_requires_explicit_quotes_and_original_text(passages, text: str) -> None:
    refs, quotes, reason = verify_unit({"text": text, "refs": [1]}, passages)
    assert not refs and not quotes and reason
    units, _ = kinds()["briefing"].validate(
        json.dumps({"units": [{"text": text, "refs": [1]}]}), {1}, passages
    )
    assert units[0]["unverified"] and not units[0]["refs"]


def test_separate_quotes_never_cover_the_gap_or_a_missing_quote() -> None:
    passage = "😀𠮷 營收成長３５％。 Unrelated private text. Audited\nby Mei. 營收成長３５％。"
    unit = {
        "text": "營收成長35%，並經查核。",
        "refs": [1],
        "quotes": [
            {"marker": 1, "quote": "營收成長３５％"},
            {"marker": 1, "quote": "Audited by Mei."},
        ],
    }
    refs, quotes, reason = verify_unit(unit, {1: passage})
    assert reason is None and refs == [1]
    assert [q["quote"] for q in quotes] == ["營收成長３５％", "Audited\nby Mei."]
    sections = [{"id": "summary", "units": [{**unit, "quotes": quotes}]}]
    narrowed = _narrow_artifact_citations(
        [{"marker": 1, "quote": passage, "char_start": 19, "char_end": 19 + len(passage)}],
        sections,
    )
    assert len(narrowed) == 2
    for citation, quote in zip(narrowed, quotes, strict=True):
        start = passage.index(quote["quote"])
        assert citation["char_start"] == 19 + start
        assert citation["char_end"] == 19 + start + len(quote["quote"])
        assert citation["quote"] == quote["quote"]
    assert len(sections[0]["units"][0]["refs"]) == 2
    unit["quotes"].append({"marker": 1, "quote": "This was never said."})
    assert verify_unit(unit, {1: passage})[2] is not None


def test_citation_support_can_span_verified_passages() -> None:
    passages = {1: "😀 First quote. Revenue rose ３５%.", 2: "Second quote. Dated 2026-03-17."}
    unit = {
        "text": "Revenue rose 35% on March 17, 2026.",
        "refs": [1, 2],
        "quotes": [
            {"marker": 1, "quote": "First quote."},
            {"marker": 2, "quote": "Second quote."},
        ],
    }
    refs, quotes, reason = verify_unit(unit, passages)
    assert reason is None and refs == [1, 2]
    sections = [{"units": [{**unit, "quotes": quotes}]}]
    citations = _narrow_artifact_citations(
        [
            {"marker": marker, "quote": text, "char_start": 10, "char_end": 10 + len(text)}
            for marker, text in passages.items()
        ],
        sections,
    )
    assert check_unit_figures(unit, [c["quote"] for c in citations]) is None
    assert all(
        q["quote"] in next(c["quote"] for c in citations if c["marker"] == q["marker"])
        for q in quotes
    )


@pytest.mark.parametrize(
    ("passages", "quotes_spec", "claim", "expected_first", "expected_in_second"),
    [
        (
            {
                1: "Blue marker. The treaty ended.",
                2: "See above. The price is 200 dollars.",
            },
            [
                {"marker": 1, "quote": "Blue marker."},
                {"marker": 2, "quote": "See above."},
            ],
            "The price is 200 dollars.",
            "Blue marker.",
            "200",
        ),
        (
            {
                1: "前言摘要。條約已經結束。",
                2: "詳見上文。價格是200元，日期為2026年3月17日。",
            },
            [
                {"marker": 1, "quote": "前言摘要。"},
                {"marker": 2, "quote": "詳見上文。"},
            ],
            "價格是200元，日期為2026年3月17日。",
            "前言摘要。",
            "200",
        ),
    ],
    ids=["en", "zh-Hant"],
)
def test_widening_keeps_uninvolved_passage_on_its_quote(
    passages: dict[int, str],
    quotes_spec: list[dict[str, Any]],
    claim: str,
    expected_first: str,
    expected_in_second: str,
) -> None:
    unit = {"text": claim, "refs": [1, 2], "quotes": quotes_spec}
    refs, quotes, reason = verify_unit(unit, passages)
    assert reason is None and refs == [1, 2]
    sections = [{"units": [{**unit, "quotes": quotes}]}]
    citations = _narrow_artifact_citations(
        [
            {"marker": marker, "quote": text, "char_start": 10, "char_end": 10 + len(text)}
            for marker, text in passages.items()
        ],
        sections,
    )
    by_marker = {c["marker"]: c for c in citations}
    assert by_marker[1]["quote"] == expected_first
    assert by_marker[1]["char_start"] == 10
    assert by_marker[1]["char_end"] == 10 + len(expected_first)
    assert quotes_spec[1]["quote"] in by_marker[2]["quote"]
    assert expected_in_second in by_marker[2]["quote"]
    assert check_unit_figures(unit, [c["quote"] for c in citations]) is None
    assert (
        verify_unit(
            {"text": "The price is 999 dollars.", "refs": [1, 2], "quotes": quotes_spec},
            passages,
        )[2]
        is not None
    )


def test_separate_quotes_cannot_manufacture_a_date() -> None:
    passage = "預計2026年，也提到3月17日；實際日期為2026年3月17日。"
    unit = {
        "text": "活動在2026年3月17日。",
        "refs": [1],
        "quotes": [{"marker": 1, "quote": "2026年"}, {"marker": 1, "quote": "3月17日"}],
    }
    refs, quotes, reason = verify_unit(unit, {1: passage})
    assert refs == [1] and reason is None
    sections = [{"units": [{**unit, "quotes": quotes}]}]
    citations = _narrow_artifact_citations(
        [{"marker": 1, "quote": passage, "char_start": 0, "char_end": len(passage)}],
        sections,
    )
    assert any("2026年3月17日" in c["quote"] for c in citations)

    separate_passages = {1: "預計2026年", 2: "3月17日舉行"}
    unit["refs"] = [1, 2]
    unit["quotes"] = [
        {"marker": 1, "quote": "2026年"},
        {"marker": 2, "quote": "3月17日"},
    ]
    assert verify_unit(unit, separate_passages)[2] is not None


@pytest.mark.parametrize(
    ("claim", "passage"),
    [
        ("The event is on March 5, 2027.", "The event is on March 5, 2024. Counts: 2027, 3, 5."),
        ("活動於2027年3月5日舉行。", "活動於2024年3月5日舉行，數量為2027、3、5。"),
        ("There are 2041 members.", "Published on 2041-09-17."),
        ("共有2041名會員。", "發表日期為2041年9月17日。"),
        ("The margin was -35%.", "The margin was 35%."),
        ("利潤率為－３５％。", "利潤率為３５％。"),
    ],
)
def test_figures_cannot_borrow_date_components_or_lose_signs(claim: str, passage: str) -> None:
    assert check_unit_figures({"text": claim}, [passage]) is not None


@pytest.mark.parametrize("year", [1789, 2150])
@pytest.mark.parametrize("language", ["en", "zh-Hant"])
def test_structured_dates_outside_modern_centuries_do_not_become_loose_figures(
    year: int, language: str
) -> None:
    claim = f"The event was on March 5, {year}."
    passage = f"Records: {year}, 3, 5. The event was on March 5, 2024."
    if language == "zh-Hant":
        claim = f"活動於{year}年3月5日舉行。"
        passage = f"數量為{year}、3、5。活動於2024年3月5日舉行。"
    assert check_unit_figures({"text": claim}, [passage]) is not None
    assert check_unit_figures({"text": claim}, [claim]) is None


@pytest.mark.parametrize("field", ["text", "date", "question", "choices", "subject", "dimension"])
def test_every_written_field_scans_adjacent_and_full_width_figures(field: str) -> None:
    value = "營收成長35%"
    assert check_unit_figures({field: [value] if field == "choices" else value}, ["營收成長１２％"])
    assert (
        check_unit_figures({field: [value] if field == "choices" else value}, ["營收成長３５％"])
        is None
    )


def test_repeated_prose_stays_one_paragraph_but_extraction_keeps_each_marker() -> None:
    first = {"text": "Supported", "refs": [1]}
    repeated = {"text": "Supported", "refs": [2]}
    assert len(merge_units([first], [repeated])) == 1
    assert merge_units([first], [repeated], by_ref=True) == [first, repeated]


def test_tree_continuation_merges_children_and_keeps_complete_ancestors() -> None:
    root = {"text": "Habitat", "refs": [1], "children": [{"text": "Coast", "refs": [1]}]}
    rest = {"text": "Habitat", "refs": [1], "children": [{"text": "Forest", "refs": [2]}]}
    merged = merge_units([root], [rest])
    assert len(merged) == 1
    assert [u["text"] for u in merged[0]["children"]] == ["Coast", "Forest"]


def test_admission_counts_every_attempt_and_compression_without_discounting_stale_steps() -> None:
    options: dict[str, Any] = dict(
        kind=kinds()["audio_overview"],
        params=Parameters(),
        language="en",
        context_tokens=120000,
        output_tokens=8192,
        total_tokens=600000,
        model_name="fake",
        reducer_name="fake",
    )
    plan = _compute_plan_estimate(source_tokens=100000, passage_count=100, **options)
    assert plan["within_budget"]
    assert plan["estimated_calls"] == 4 * 6
    assert plan["estimated_total_tokens"] <= 600000
    fresh = _compute_plan_estimate(source_tokens=1000, passage_count=10, **options)
    cached = _compute_plan_estimate(
        source_tokens=1000,
        passage_count=10,
        existing_steps={"section:0": {"manifest_hash": "same", "input_hash": "old"}},
        manifest_hash="same",
        **options,
    )
    assert cached["remaining_budget_tokens"] == fresh["remaining_budget_tokens"]
    reduced = _compute_plan_estimate(
        source_tokens=180000,
        passage_count=200,
        reducer_context_tokens=32000,
        reducer_output_tokens=4096,
        **options,
    )
    # Four attempts for every map and every optional compression, plus all six sections.
    assert reduced["estimated_calls"] == 8 * reduced["map_calls"] + 24


def test_html_and_csv_export_link_to_the_quote_range() -> None:
    from glm.studio.render import export

    artifact = {
        "title": "Example <script>alert(1)</script>",
        "kind": "quiz",
        "language": "en",
        "content": {
            "sections": [
                {
                    "units": [
                        {
                            "text": "Supported",
                            "question": "Which?",
                            "choices": ["Supported", "Other"],
                            "correct": 0,
                            "refs": [7],
                            "unverified": True,
                            "unverified_reason": "check figures",
                        }
                    ]
                }
            ]
        },
        "citations": [
            {
                "marker": 7,
                "source_id": "source",
                "source_title": "Research",
                "version": 2,
                "char_start": 11,
                "char_end": 23,
                "quote": "Supported",
            }
        ],
    }
    page = export(artifact, "html", slug="notebook")[0].decode()
    csv = export(artifact, "csv", slug="notebook")[0].decode("utf-8-sig")
    assert '<a href="/n/notebook/passage?' in page and "start=11&amp;end=23" in page
    assert "<script>" not in page and "Unverified" in page
    assert "/n/notebook/passage?" in csv and "start=11&end=23" in csv
    assert "unverified" in csv
