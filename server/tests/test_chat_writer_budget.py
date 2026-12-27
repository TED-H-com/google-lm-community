"""Recorder tests for the plain Chat writer's configured input/output caps."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from archive_support import fake_profiles

from glm.answer.kinds import CitedMarkdown
from glm.answer.service import Answers, Prepared
from glm.answer.settings import AnswerSettings
from glm.answer.types import MessageRequest
from glm.db.registry import DatabaseRegistry
from glm.llm.base import Final, Options, Turn
from glm.llm.profiles import Profile
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import Hit


@pytest.mark.parametrize(
    ("input_cap", "output_cap", "history_size", "expected_output"),
    [
        (1024, 512, 600, None),
        (2048, 512, 1, 512),
        (2048, 512, 600, None),
        (8192, 512, 600, 512),
        (None, 8192, 600, 4096),
        (None, 512, 600, 512),
        (None, None, 600, 4096),
    ],
)
@pytest.mark.parametrize("factory", [False, True])
async def test_initial_chat_request_limits(
    factory: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_cap: int | None,
    output_cap: int | None,
    history_size: int,
    expected_output: int | None,
) -> None:
    profiles = fake_profiles(tmp_path)
    calls: list[tuple[list[Turn], int]] = []
    builds: list[Profile] = []

    class Recorder:
        async def stream(
            self, _system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Final, None]:
            calls.append((turns, options.max_output_tokens))
            yield Final("No context found.", "stop")

    def build(profile: Profile) -> Recorder:
        builds.append(profile)
        return Recorder()

    async def plan(*_args: Any, **_kwargs: Any) -> SearchPlan:
        return SearchPlan(query="What is the answer?")

    async def context(*_args: Any, **_kwargs: Any) -> tuple[str, list[Hit], dict[str, Any]]:
        return "full", [], {}

    answers = Answers(
        DatabaseRegistry(),
        profiles=profiles,
        settings=AnswerSettings(answer_max_output_tokens=4096, answer_history_tokens=8000),
    )
    monkeypatch.setattr(profiles, "build", build)
    monkeypatch.setattr(answers, "plan", plan)
    monkeypatch.setattr(answers, "context", context)
    prepared = Prepared(
        "probe",
        "",
        MessageRequest(content="What is the answer?"),
        "chat",
        Profile(provider="fake", max_input_tokens=input_cap, max_output_tokens=output_cap),
        {},
        history=[Turn(role="user", content="background detail " * history_size)],
        auto_title=False,
    )
    if factory:
        prepared.kind = lambda request: CitedMarkdown(request)
    exchange = await answers.answer(prepared)
    message = exchange.assistant_message
    if expected_output is None:
        assert not builds
        assert not calls
        assert message.status == "failed"
        assert message.error and message.error["code"] == "model_input_too_large"
    else:
        assert message.status == "completed"
        assert builds == [prepared.profile]
        assert len(calls) == 1
        assert calls[0][1] == expected_output
        assert "background detail" in calls[0][0][0].content
