"""Fast planning decisions with scripted replies and notebook language counts."""

import json
from pathlib import Path

import pytest
from answer_data import seed
from archive_support import fake_profiles
from conftest import Sandbox

from glm.answer.settings import AnswerSettings
from glm.db.sql import transaction
from glm.dto import SourcePatch
from glm.llm.fake import FakeModel
from glm.retrieve import planning
from glm.retrieve.types import SearchRequest
from glm.store import sources

EN = "Where is the 「燕鷗」 checklist stored?"
ZH = "「燕鷗」的檢查清單存在哪裡？"
ZH_EN_NAME = "「Paper Lantern」的檢查清單存在哪裡？"
EN_EN_NAME = "Where is the 「Paper Lantern」 checklist stored?"


@pytest.mark.parametrize(
    ("question", "translation", "chinese_sources", "target", "expected"),
    [
        (EN, ZH, 2, "Traditional Chinese (Taiwan)", "expanded"),
        (EN, ZH, 1, "Traditional Chinese (Taiwan)", "expanded"),
        (ZH_EN_NAME, EN_EN_NAME, 0, "English", "expanded"),
        (EN, ZH, 0, None, "sources_match_question_language"),
        (ZH_EN_NAME, EN_EN_NAME, 2, None, "sources_match_question_language"),
        ("UTC", "UTC", 2, None, "identifier_only"),
        (
            EN,
            "Checklist storage for 「燕鷗」?",
            1,
            "Traditional Chinese (Taiwan)",
            "translation_same_language",
        ),
        (EN, "檢查清單存在哪裡？", 1, "Traditional Chinese (Taiwan)", "protected_literal_changed"),
    ],
)
async def test_fast_direction_uses_prose_not_protected_name(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    translation: str,
    chinese_sources: int,
    target: str | None,
    expected: str,
) -> None:
    records = await seed(db.registry, db.slug, [("First", "One"), ("Second", "Two")])
    async with db.connection() as conn, transaction(conn):
        for index, (source, _) in enumerate(records):
            ratio = 1.0 if index < chinese_sources else 0.0
            await sources.update(conn, source.id, SourcePatch(metadata={"han_ratio": ratio}))
    profiles = fake_profiles(tmp_path)
    model = FakeModel(translations={question: translation})
    monkeypatch.setattr(profiles, "build", lambda _: model)
    planner = planning.SearchPlanner(
        db.registry, profiles, AnswerSettings(answer_bilingual_preview=True)
    )
    result = await planner.plan(db.slug, SearchRequest(query=question), notebook_settings={})
    calls = [json.loads(turns[0].content) for _, turns in model.calls]
    if target is None:
        assert not calls
        assert result.reason == expected
    else:
        assert len(calls) == 1
        assert calls[0]["question"] == question
        assert calls[0]["translation_language"] == target
        if expected == "expanded":
            assert result.status == expected and result.translation == translation
        else:
            assert result.status == "fallback" and result.reason == expected
