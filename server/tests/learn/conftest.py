from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def learning_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "learn-models.toml"
    path.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n')
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))
    monkeypatch.setenv("GLM_LEARN_SEARCH_PROVIDER", "fake")
    monkeypatch.setenv("GLM_LEARN_FAKE_RESULTS", "[]")
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "true")
