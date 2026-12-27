from datetime import UTC, datetime

from glm.answer.types import Citation, Message
from glm.evaluate.dataset import Evidence, Fact, Question
from glm.evaluate.results import aggregate, report
from glm.evaluate.scoring import answer_score, locate


def test_verified_gold_requires_one_citation_to_pass_both_checks():
    evidence_quote = "審查在週三"
    inventory = {
        "gold": {"id": "gold", "text": "𠮷：" + evidence_quote, "version": 3},
        "other": {"id": "other", "text": "例行保養", "version": 1},
    }
    q = Question(
        id="witness",
        question="審查哪一天？",
        language="zh-Hant",
        category="lookup-zh",
        answerable=True,
        evidence=[Evidence(document="gold", quote=evidence_quote)],
        facts=[Fact(accept=["週三"])],
    )
    gold = locate(q, inventory)
    correct = Citation(
        marker=1,
        chunk_id="chunk-a",
        source_id="gold",
        source_title="gold",
        source_kind="file",
        provenance="original",
        version=3,
        char_start=2,
        char_end=2 + len(evidence_quote),
        quote=evidence_quote,
        page_from=None,
        page_to=None,
        heading_path=None,
    )
    unrelated = correct.model_copy(
        update={
            "marker": 2,
            "chunk_id": "chunk-b",
            "source_id": "other",
            "version": 1,
            "char_start": 0,
            "char_end": 4,
            "quote": "例行保養",
        }
    )
    bad = correct.model_copy(update={"quote": "審查在週五"})
    stale = correct.model_copy(update={"version": 2})
    msg = Message(
        id="answer",
        thread_id="eval",
        role="assistant",
        content="審查在週三",
        status="completed",
        evidence="grounded",
        citations=[bad, unrelated],
        created_at=datetime.now(UTC),
    )

    def score(citations, warnings=None):
        return answer_score(
            q,
            msg.model_copy(update={"citations": citations}),
            gold,
            inventory,
            {"warnings": warnings or []},
        )

    split = score([bad, unrelated])
    assert split["gold_citation_recall"] == 1.0
    assert split["verified_citation_precision"] == 0.5
    assert split["verified_gold_citation_recall"] == 0.0
    assert score([correct, unrelated], ["Unmatched marker [1]"])["verified_gold_cited"] == [False]
    assert score([stale])["verified_gold_cited"] == [False]
    assert score([correct.model_copy(update={"provenance": "derived"})])["verified_gold_cited"] == [
        False
    ]

    complete = score([correct, unrelated])
    assert complete["verified_gold_citation_recall"] == 1.0
    absent = score([])
    assert absent["verified_gold_citation_recall"] == 0.0
    assert absent["verified_citation_precision"] is None
    totals = aggregate(
        [{"status": "ok", "answerable": True, "metrics": m} for m in (split, complete, absent)]
    )
    assert totals["citation_evidence_totals"] == {
        "answers_scored": 3,
        "answers_without_citations": 1,
        "gold_items": 3,
        "verified_gold_items": 1,
    }
    assert totals["verified_gold_citation_recall:n"] == 3
    assert totals["verified_citation_precision:n"] == 2
    markdown = report(
        {
            "config": {"kind": "answers", "dataset": "fixture"},
            "code": {"commit": "fixture"},
            "aggregates": {"test/overall": totals},
        }
    )
    assert "1/3 gold items verified; 1/3 scored answers had no citations." in markdown
