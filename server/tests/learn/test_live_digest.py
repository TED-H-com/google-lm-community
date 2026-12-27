"""One explicitly requested, bounded live-model digest of multilingual original material."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from answer_data import seed
from learn_support import Sandbox, run

from glm.learn.settings import Policy
from glm.store import ingestion, learn, sources


def live_models_file() -> str | None:
    models = os.environ.get("GLM_LIVE_MODELS_FILE")
    if models and Path(models).is_file():
        return models
    return None


@pytest.mark.live
async def test_live_multilingual_digest(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    models = live_models_file()
    if models is None:
        pytest.skip("Set GLM_LIVE_MODELS_FILE to a live models profile")
    monkeypatch.setenv("GLM_MODELS_FILE", models)
    originals = [
        (
            "臺北步行路線調查",
            "11 月 10 日更新：原本只到公園的遮蔭步行路線，現在延伸至捷運站。"
            "新增的 600 公尺路段有連續樹蔭，可讓轉乘乘客避開日曬。"
            "志工𠮷田已完成現場確認😀。",
        ),
        (
            "Access audit",
            "The station extension has two curb ramps. The eastern ramp is blocked by "
            "construction until 15 November. Wheelchair users can use the western ramp. "
            "The audit does not establish a travel-time saving.",
        ),
        (
            "下一次調查",
            "11 月 17 日將複查東側無障礙坡道是否恢復通行。"
            "在複查之前，對外路線說明仍應標示西側入口。",
        ),
    ]
    await seed(db.registry, db.slug, originals)
    result = await run(
        db,
        Policy(
            language="zh-Hant",
            model_profile="codex_fast",
            model_calls=1,
            model_tokens=8000,
            watches=False,
            gaps=False,
            guides=False,
            overview=False,
            quality=False,
        ),
        force_digest=True,
    )
    async with db.connection() as conn:
        source = await sources.get(conn, result["digest_source_id"])
        assert source and source.provenance == "derived" and not source.enabled
        version = await ingestion.version(conn, source.id)
        usage = await learn.usage(conn)
    text = version["text_content"]
    print("LIVE_USAGE", usage)
    print("LIVE_DIGEST_BEGIN\n" + text + "\nLIVE_DIGEST_END")
    assert usage["model_calls"] == 1
    assert "## 今日重點" in text and "模型摘要暫停" not in text
    assert "/passage?source=" in text


def test_live_digest_skips_when_glm_live_models_file_is_unset(tmp_path: Path) -> None:
    """The learning fixture's GLM_MODELS_FILE does not stand in for a live profile."""
    env = os.environ.copy()
    env.pop("GLM_LIVE_MODELS_FILE", None)
    env.pop("GLM_MODELS_FILE", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    for name in [key for key in env if key.startswith("PYTEST_XDIST_")]:
        env.pop(name)
    # The caller exports its own --basetemp. A nested pytest must not reuse it:
    # the first process to finish removes that directory, including other workers.
    nested = tmp_path / "nested"
    nested.mkdir()
    env["TMPDIR"] = str(tmp_path / "tmp")
    (tmp_path / "tmp").mkdir()
    env["PYTEST_ADDOPTS"] = f"--basetemp={nested}"
    server = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/learn/test_live_digest.py",
            "-m",
            "live",
            "-q",
            "-rs",
            "--tb=line",
        ],
        cwd=server,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=150,
        check=False,
    )
    output = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, output
    assert "Set GLM_LIVE_MODELS_FILE to a live models profile" in output
    assert "KeyError" not in output
