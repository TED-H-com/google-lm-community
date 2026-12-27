"""Check Chat caps against the text units built by each provider."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from archive_support import fake_profiles

from glm.answer.service import Answers, Prepared
from glm.answer.types import MessageRequest
from glm.db.registry import DatabaseRegistry
from glm.embed import estimate_tokens
from glm.llm.base import ChatModel, Turn
from glm.llm.cli import format_stdin
from glm.llm.fake import FakeModel
from glm.llm.openai_compat import OpenAICompatModel
from glm.llm.profiles import Profile
from glm.llm.reply_gate import RULE
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import Hit


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Answers:
    answers = Answers(DatabaseRegistry(), fake_profiles(tmp_path))

    async def plan(*args: Any, **kwargs: Any) -> SearchPlan:
        return SearchPlan(query="Summary?")

    async def context(*args: Any, **kwargs: Any) -> tuple[str, list[Hit], dict[str, Any]]:
        return "full", [], {}

    monkeypatch.setattr(answers, "plan", plan)
    monkeypatch.setattr(answers, "context", context)
    return answers


def request(profile: Profile, count: int, words: int = 1) -> Prepared:
    history = [
        Turn(role="assistant" if i % 2 else "user", content=("ok " * words).strip())
        for i in range(count)
    ]
    return Prepared(
        "probe", "", MessageRequest(content="Summary?"), "chat", profile, {}, history=history
    )


@pytest.mark.parametrize(
    ("runner", "count", "words", "cap"),
    [("codex", 3, 121, 1600), ("claude", 3, 121, 1600), ("codex", 90, 1, 2048)],
)
async def test_cli_history_framing_exceeds_cap(
    chat: Answers, monkeypatch: pytest.MonkeyPatch, runner: str, count: int, words: int, cap: int
) -> None:
    profile = Profile.model_validate(dict(provider="cli", runner=runner, max_input_tokens=cap))
    prepared = request(profile, count, words)
    builds = []

    def build(profile: Profile) -> FakeModel:
        builds.append(profile)
        return FakeModel()

    monkeypatch.setattr(chat.profiles, "build", build)
    message = (await chat.answer(prepared)).assistant_message
    assert not builds
    assert message.status == "failed"
    assert message.error and message.error["code"] == "model_input_too_large"


@pytest.mark.parametrize(
    ("runner", "count"),
    [(None, 90), ("codex", 90), ("agy", 3), ("claude", 3), ("grok", 0)],
)
async def test_exact_built_prompt_boundary(
    chat: Answers, monkeypatch: pytest.MonkeyPatch, runner: str | None, count: int
) -> None:
    profile = (
        Profile.model_validate(dict(provider="cli", runner=runner))
        if runner
        else Profile(provider="openai_compat", base_url="https://fixture.invalid")
    )
    prepared = request(profile, count)
    prepared.instructions = "請用繁體中文 😀"
    builds = []
    messages: list[dict[str, str]] = []

    def record(req: httpx.Request) -> httpx.Response:
        messages.extend(json.loads(req.content)["messages"])
        return httpx.Response(200, text="data: [DONE]\n\n")

    writer = FakeModel()

    def build(profile: Profile) -> ChatModel:
        builds.append(profile)
        if profile.base_url:
            return OpenAICompatModel(
                profile.base_url, "test", transport=httpx.MockTransport(record)
            )
        return writer

    monkeypatch.setattr(chat.profiles, "build", build)
    # Measure an uncapped request independently, including any client preferences.
    assert (await chat.answer(prepared)).assistant_message.status == "completed"
    if runner:
        [(system, turns)] = writer.calls
        assert len(turns) == count + 1
        if runner == "claude":
            system += "\n\n" + RULE
        measured = estimate_tokens(format_stdin(runner, system, turns))
        if runner in {"claude", "grok"}:
            measured += estimate_tokens(system)
    else:
        system_message, *history = messages
        assert system_message["role"] == "system" and len(history) == count + 1
        measured = estimate_tokens(system_message["content"]) + sum(
            estimate_tokens(f"{m['role']}\n{m['content']}") for m in history
        )
    prepared.profile.max_input_tokens = measured
    assert (await chat.answer(prepared)).assistant_message.status == "completed"
    assert len(builds) == 2
    prepared.profile.max_input_tokens = measured - 1
    refused = (await chat.answer(prepared)).assistant_message
    assert refused.status == "failed"
    assert refused.error and refused.error["code"] == "model_input_too_large"
    assert len(builds) == 2
