"""Keep planned evaluation on the same Fast selection as the notebook."""

import hashlib
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import Sandbox

from glm.db.sql import transaction
from glm.dto import NotebookPatch
from glm.evaluate import runners
from glm.evaluate.dataset import Dataset
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.retrieve.planning import (
    FIRST_TURN_TRANSLATION_SYSTEM,
    PLAN_SYSTEM,
    PREVIEW_PLAN_SYSTEM,
    SearchPlanner,
)
from glm.store import notebook


@pytest.fixture
def planned_eval(db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    models_file = tmp_path / "models.toml"
    models_file.write_text(
        """
[profiles.remote]
provider = "openai_compat"
model = "remote-model"
base_url = "https://example.invalid/v1"
api_key_env = "GLM_TEST_UNSET_FAST_KEY"
[profiles.local]
provider = "openai_compat"
model = "local-model"
base_url = "http://127.0.0.1:31999/v1"
[profiles.other]
provider = "openai_compat"
model = "other-model"
base_url = "http://127.0.0.1:31999/v1"
[profiles.fake]
provider = "fake"
[defaults]
fast = "remote"
"""
    )
    monkeypatch.delenv("GLM_TEST_UNSET_FAST_KEY", raising=False)
    profiles = Profiles(ModelSettings(models_file=models_file))
    monkeypatch.setattr(runners, "Profiles", lambda: profiles)
    search = AsyncMock()
    monkeypatch.setattr(runners, "search", search)

    async def select_fast(name: str) -> None:
        async with db.connection() as conn, transaction(conn):
            await notebook.update(conn, NotebookPatch(settings={"models": {"fast": name}}))

    # No questions or documents: exercise preflight and journals without model calls.
    dataset_mock = Mock(spec=Dataset)
    dataset_mock.documents = []
    dataset_mock.select.return_value = []
    dataset_mock.fingerprint.return_value = "synthetic"
    dataset = cast(Dataset, dataset_mock)
    return db.registry, dataset, select_fast, profiles, search


@pytest.mark.asyncio
async def test_notebook_fast_override_and_resume(planned_eval, tmp_path: Path) -> None:
    registry, dataset, select_fast, _, search = planned_eval
    await select_fast("local")
    output = tmp_path / "planned.json"
    result = await runners.run_retrieval(
        registry, "test", dataset, variants=["planned"], live_plan=True, output=output
    )
    assert result["config"]["fast_model"] == {
        "profile": "local",
        "provider": "openai_compat",
        "model": "local-model",
    }
    journal = output.with_suffix(".json.jsonl")
    original = journal.read_bytes()
    await select_fast("other")
    with pytest.raises(ValueError, match="Result configuration changed"):
        await runners.run_retrieval(
            registry, "test", dataset, variants=["planned"], live_plan=True, output=output
        )
    assert journal.read_bytes() == original
    search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "message"), [("remote", "Fast profile is unavailable"), ("fake", "non-fake")]
)
async def test_planned_rejects_unusable_override_but_hybrid_still_works(
    planned_eval, tmp_path: Path, override: str, message: str
) -> None:
    registry, dataset, select_fast, profiles, search = planned_eval
    profiles.settings.models_file.write_text(
        profiles.settings.models_file.read_text().replace('fast = "remote"', 'fast = "local"')
    )
    await select_fast(override)
    output = tmp_path / "planned.json"
    with pytest.raises(ValueError, match=message):
        await runners.run_retrieval(
            registry, "test", dataset, variants=["planned"], live_plan=True, output=output
        )
    assert not output.exists()
    assert not output.with_suffix(".json.jsonl").exists()
    hybrid = await runners.run_retrieval(registry, "test", dataset, variants=["hybrid"])
    assert "fast_model" not in hybrid["config"]
    assert "default_planner_prompt_sha256" not in hybrid["config"]
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_fake_planner_is_a_non_live_test_only(planned_eval) -> None:
    registry, dataset, select_fast, profiles, _ = planned_eval
    await select_fast("fake")
    planner = SearchPlanner(registry, profiles)
    result = await runners.run_retrieval(
        registry, "test", dataset, variants=["planned"], planner=planner
    )
    assert result["config"]["fast_model"]["provider"] == "fake"
    with pytest.raises(ValueError, match="non-fake"):
        await runners.run_retrieval(
            registry, "test", dataset, variants=["planned"], live_plan=True, planner=planner
        )


async def test_prompt_identity_and_resume(
    planned_eval, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, dataset, select_fast, profiles, _ = planned_eval
    await select_fast("fake")

    async def evaluate(mode: str, planner: SearchPlanner, output: Path) -> dict:
        if mode == "answers":
            return await runners.run_answers(
                registry, "test", dataset, model="fake", output=output, profiles=profiles
            )
        return await runners.run_retrieval(
            registry, "test", dataset, variants=["planned"], planner=planner, output=output
        )

    for index, system in enumerate((PLAN_SYSTEM, PREVIEW_PLAN_SYSTEM, PREVIEW_PLAN_SYSTEM)):
        monkeypatch.setenv("GLM_ANSWER_BILINGUAL_PREVIEW", str(index > 0))
        monkeypatch.setenv("GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY", str(index == 2))
        planner = SearchPlanner(registry, profiles)
        for mode in ("answers", "planned"):
            if index:
                with pytest.raises(ValueError, match="Result configuration changed"):
                    await evaluate(mode, planner, tmp_path / f"{mode}-{index - 1}.json")
            result = await evaluate(mode, planner, tmp_path / f"{mode}-{index}.json")
            config = result["config"]
            assert (
                config["default_planner_prompt_sha256"]
                == hashlib.sha256(system.encode()).hexdigest()
            )
            if index == 2:
                assert (
                    config["first_turn_translation_prompt_sha256"]
                    == hashlib.sha256(FIRST_TURN_TRANSLATION_SYSTEM.encode()).hexdigest()
                )
            else:
                assert "first_turn_translation_prompt_sha256" not in config
