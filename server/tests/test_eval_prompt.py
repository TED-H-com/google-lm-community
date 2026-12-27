"""The Preview planner examples must not repeat evaluated questions."""

import unicodedata

from glm.answer.settings import AnswerSettings
from glm.db.registry import DatabaseRegistry
from glm.evaluate.dataset import Dataset
from glm.retrieve.planning import SearchPlanner


def normalized(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def test_planning_examples_are_disjoint_from_evaluation_questions() -> None:
    corpus = Dataset().questions
    bilingual = [q for q in corpus if q.category in {"cross-en-zh", "cross-zh-en"}]
    assert len(bilingual) == 32
    planner = SearchPlanner(
        DatabaseRegistry(), settings=AnswerSettings(answer_bilingual_preview=True)
    )
    system = normalized(planner.plan_system)
    assert [q.id for q in corpus if normalized(q.question) in system] == []
    assert system.count(normalized("紙燈籠（Paper Lantern）")) == 1
    assert system.count(normalized("Glass Orchard (玻璃果園)")) == 1
