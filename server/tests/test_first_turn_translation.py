"""Opt-in plain first-turn translation preserves the question and planner gates."""

from pathlib import Path

import pytest
from archive_support import fake_profiles

from glm.answer.settings import AnswerSettings
from glm.db.registry import DatabaseRegistry
from glm.llm.base import Delta, Final, Options, Turn
from glm.retrieve.planning import SearchPlanner
from glm.retrieve.types import SearchRequest

QUESTION = "Where does the notebook store record AX-417?"
TRANSLATION = "筆記本將 AX-417 紀錄存放在哪裡？"


@pytest.mark.parametrize(
    ("output", "finish", "reason"),
    [
        (TRANSLATION, "stop", None),
        (TRANSLATION, "length", "translation_incomplete"),
        (TRANSLATION, None, "translation_incomplete"),
        ("筆記本將紀錄存放在哪裡？", "stop", "protected_literal_changed"),
        ("Where is record AX-417?", "stop", "translation_same_language"),
        ("第一行 AX-417\n第二行", "stop", "invalid_translation"),
    ],
)
async def test_translation_scope_and_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    finish: str | None,
    reason: str | None,
) -> None:
    profiles = fake_profiles(tmp_path)
    systems: list[str] = []

    class Recorder:
        async def stream(self, system: str, _turns: list[Turn], _options: Options):
            systems.append(system)
            yield Delta(output)
            if finish is not None:
                yield Final(output, finish)

    async def needs_translation(*_args):
        return True

    planner = SearchPlanner(
        DatabaseRegistry(),
        profiles,
        AnswerSettings(answer_bilingual_preview=True, answer_first_turn_translate_only=True),
    )
    monkeypatch.setattr(planner, "needs_translation", needs_translation)
    monkeypatch.setattr(profiles, "build", lambda _: Recorder())
    result = await planner.plan("probe", SearchRequest(query=QUESTION), notebook_settings={})
    assert systems[0].startswith("Translate the question field into Traditional Chinese")
    assert result.query == QUESTION
    assert result.reason == reason
    assert result.translation == (TRANSLATION if reason is None else None)
    assert result.status == ("expanded" if reason is None else "fallback")


@pytest.mark.parametrize(
    "enabled,history", [(False, []), (True, [Turn(role="user", content="Earlier")])]
)
async def test_stock_prompt_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    history: list[Turn],
) -> None:
    profiles = fake_profiles(tmp_path)
    systems = []

    class Recorder:
        async def stream(self, system: str, _turns: list[Turn], _options: Options):
            systems.append(system)
            yield Final("{}", "stop")

    async def needs_translation(*_args):
        return True

    planner = SearchPlanner(
        DatabaseRegistry(),
        profiles,
        AnswerSettings(answer_bilingual_preview=True, answer_first_turn_translate_only=enabled),
    )
    monkeypatch.setattr(planner, "needs_translation", needs_translation)
    monkeypatch.setattr(profiles, "build", lambda _: Recorder())
    await planner.plan("probe", SearchRequest(query=QUESTION), history, notebook_settings={})
    assert systems[0].startswith("Plan a search")
