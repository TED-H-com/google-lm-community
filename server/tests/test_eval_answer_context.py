"""Measure ranked and selected primary passages separately from citations."""

import asyncio
from typing import Any

import pytest
from answer_data import seed
from conftest import Sandbox
from typer.testing import CliRunner

from glm.answer import service
from glm.answer.prompt import payload
from glm.answer.types import MessageRequest
from glm.cli.commands import eval as eval_cli
from glm.embed import estimate_tokens
from glm.evaluate.results import aggregates
from glm.evaluate.runners import AnswerContextMode
from glm.evaluate.scoring import answer_context_score, effective_context_mode
from glm.llm.profiles import Profile
from glm.retrieve.types import SearchRequest, SearchResult
from glm.store import evaluate, retrieval


def test_answer_context_cli_requests_forced_retrieval(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def answer_stub(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {}

    def run_stub(operation: Any) -> None:
        asyncio.run(operation(None))

    monkeypatch.setattr(eval_cli, "run_answers", answer_stub)
    monkeypatch.setattr(eval_cli, "run", run_stub)
    runner = CliRunner()
    valid = runner.invoke(
        eval_cli.app, ["answers", "eval", "--model", "fake", "--context-mode", "retrieval"]
    )
    assert valid.exit_code == 0, valid.output
    assert captured["context_mode"] == "retrieval"
    invalid = runner.invoke(
        eval_cli.app, ["answers", "eval", "--model", "fake", "--context-mode", "random"]
    )
    assert invalid.exit_code == 2


@pytest.mark.parametrize(
    ("requested", "include_ranked_gold", "effective", "ranked", "writer"),
    [("auto", False, "full", 0.0, 1.0), ("retrieval", True, "retrieval", 1.0, 0.0)],
)
async def test_answer_context_separates_ranking_from_writer_payload(
    db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    requested: AnswerContextMode,
    include_ranked_gold: bool,
    effective: str,
    ranked: float,
    writer: float,
) -> None:
    other_text = "Interim operations note."
    gold_text = "雙語來源：𠀀溫度上限。"
    await seed(db.registry, db.slug, [("Other", other_text), ("Target", "Reference " + gold_text)])
    async with db.connection() as conn:
        passages = await retrieval.full_context(conn, SearchRequest(query="limit"))
        ranges = await evaluate.passage_ranges(conn)
    other = next(hit for hit in passages if hit.chunk.text == other_text)
    target = next(hit for hit in passages if gold_text in hit.chunk.text)
    hits = [other, target] if include_ranked_gold else [other]

    async def search_stub(*_args: Any, **_kwargs: Any) -> SearchResult:
        return SearchResult(query="limit", mode="hybrid", hits=hits, timing_ms={})

    # Control the rank order while exercising real Oracle full-context and range reads.
    monkeypatch.setattr(service, "search", search_stub)
    answers = service.Answers(db.registry)
    answers.settings.answer_context_tokens = estimate_tokens(payload("", [other]))
    prepared = service.Prepared(
        slug=db.slug,
        thread_id="",
        request=MessageRequest(content="limit", context_mode=requested),
        profile_name="fake",
        profile=Profile(provider="fake", model="fake"),
        notebook_settings={"answers": {"full_threshold_tokens": 1000}},
    )
    mode, chosen, trace = await answers.context(prepared, "limit")
    assert mode == effective
    assert (gold_text in payload("limit", chosen)) is bool(writer)
    gold = [{"source_id": target.source.id, "version": 1, "start": 10, "end": 10 + len(gold_text)}]
    metrics = answer_context_score(gold, trace, ranges)
    assert metrics["ranked_gold_passage_recall"] == ranked
    assert metrics["writer_gold_passage_recall"] == writer
    assert metrics["ranked_gold_range_coverage"] == ranked
    assert metrics["writer_gold_range_coverage"] == writer
    assert answer_context_score(gold, {}, ranges)["writer_gold_passage_recall"] is None
    assert answer_context_score(gold, trace, {})["ranked_gold_passage_recall"] is None
    by_direction = aggregates(
        [
            {
                "variant": "fake",
                "category": "cross-en-zh",
                "language_pair": "en->zh-Hant",
                "status": "ok",
                "answerable": True,
                "context": {"effective_mode": mode},
                "metrics": metrics,
            }
        ]
    )
    group = by_direction[f"fake/context/{effective}/language/en->zh-Hant"]
    assert group["ranked_gold_passage_recall"] == ranked
    assert group["writer_gold_passage_recall:n"] == 1


def test_answer_context_union_counts_split_ranges_and_unknown_rows() -> None:
    quote = "核准門檻為 46 分鐘。"
    assert len(quote) == 12
    gold = [{"source_id": "zh", "version": 1, "start": 0, "end": len(quote)}]
    ranges = {
        "first": {"source_id": "zh", "version": 1, "char_start": 0, "char_end": 7},
        "second": {"source_id": "zh", "version": 1, "char_start": 7, "char_end": 12},
        "duplicate": {"source_id": "zh", "version": 1, "char_start": 0, "char_end": 6},
        "wrong-version": {"source_id": "zh", "version": 2, "char_start": 0, "char_end": 12},
    }
    trace = {
        "mode": "retrieval",
        "hits": [{"chunk_id": "first"}, {"chunk_id": "second"}],
        "passage_ids": ["first", "duplicate", "wrong-version"],
    }
    metrics = answer_context_score(gold, trace, ranges)
    assert metrics["ranked_gold_passage_recall"] == metrics["writer_gold_passage_recall"] == 0
    assert metrics["ranked_gold_range_coverage_by_item"] == [1.0]
    assert metrics["writer_gold_range_coverage_by_item"] == [7 / 12]
    missing = answer_context_score(gold, {}, ranges)
    assert missing["ranked_gold_range_coverage_by_item"] == [None]
    assert missing["writer_gold_range_coverage_by_item"] == [None]
    base = {
        "variant": "fake",
        "category": "cross-en-zh",
        "language_pair": "en->zh-Hant",
        "answerable": True,
    }
    grouped = aggregates(
        [
            {
                **base,
                "status": "ok",
                "context": {"effective_mode": "retrieval"},
                "metrics": metrics,
            },
            {**base, "status": "error", "context": None, "metrics": missing},
        ]
    )
    assert grouped["fake/language/en->zh-Hant"]["n"] == 2
    assert grouped["fake/language/en->zh-Hant"]["ranked_gold_range_coverage:n"] == 1
    assert grouped["fake/context/unknown/language/en->zh-Hant"]["n"] == 1
    assert grouped["fake/context/unknown/language/en->zh-Hant"]["writer_gold_range_coverage:n"] == 0


def test_answer_context_preliminary_trace_is_not_an_empty_search() -> None:
    gold = [{"source_id": "zh", "version": 1, "start": 0, "end": 12}]
    ranges = {"gold": {"source_id": "zh", "version": 1, "char_start": 0, "char_end": 12}}
    # Stored trace before context(), after successful selection with no hits,
    # and after selection when subsequent writer construction fails.
    opening = {"mode": "retrieval", "hits": [], "parameters": {"context_mode": "retrieval"}}
    empty = {"mode": "retrieval", "hits": [], "passage_ids": []}
    writer_failure = {
        "mode": "retrieval",
        "hits": [{"chunk_id": "gold"}],
        "passage_ids": ["gold"],
    }
    rows = []
    for trace, status in ((opening, "error"), (empty, "ok"), (writer_failure, "error")):
        mode = effective_context_mode(trace)
        rows.append(
            {
                "variant": "fake",
                "category": "cross-en-zh",
                "language_pair": "en->zh-Hant",
                "answerable": True,
                "status": status,
                "context": {"effective_mode": mode} if mode else None,
                "metrics": answer_context_score(gold, trace, ranges),
            }
        )
    ranked = "ranked_gold_range_coverage"
    selected = "writer_gold_range_coverage"
    assert [r["metrics"][ranked] for r in rows] == [None, 0.0, 1.0]
    assert [r["metrics"][selected] for r in rows] == [None, 0.0, 1.0]
    results = aggregates(rows)
    assert results["fake/context/unknown/language/en->zh-Hant"]["errors"] == 1
    reached = results["fake/context/retrieval/language/en->zh-Hant"]
    assert reached["errors"] == 1
    assert reached[f"{ranked}:n"] == 2
    assert reached[ranked] == 0.5
    assert aggregates([rows[0], rows[2]])["fake/overall"][ranked] == 1.0
