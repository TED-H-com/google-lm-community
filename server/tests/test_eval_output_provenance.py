"""Offline checks for disposable evaluation freshness and code provenance."""

import os
import subprocess
from pathlib import Path

import pytest

from glm.evaluate import results


@pytest.mark.parametrize("suffix", ["", ".jsonl"])
def test_disposable_gate_rejects_existing_output_before_uv(tmp_path: Path, suffix: str) -> None:
    output = tmp_path / "retrieval.json"
    existing = tmp_path / f"{output.name}{suffix}"
    existing.write_text("previous run\n", encoding="utf-8")
    mock_uv = tmp_path / "uv"
    mock_uv.write_text('#!/bin/sh\ntouch "$UV_WAS_CALLED"\nexit 42\n', encoding="utf-8")
    mock_uv.chmod(0o755)
    called = tmp_path / "uv-called"
    root = Path(__file__).resolve().parents[2]
    run = subprocess.run(
        ["bash", str(root / "eval/run.sh")],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "UV_WAS_CALLED": str(called),
            "GLM_EVAL_OUTPUT": str(output),
            "GLM_TEST_ADMIN_DSN": "unused",
            "GLM_TEST_ADMIN_USER": "unused",
            "GLM_TEST_ADMIN_PASSWORD": "unused",
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert "choose a new GLM_EVAL_OUTPUT" in run.stderr
    assert not called.exists()
    assert existing.read_text(encoding="utf-8") == "previous run\n"


def test_fresh_journal_refuses_reuse_but_explicit_resume_keeps_rows(tmp_path: Path) -> None:
    target = tmp_path / "retrieval.json"
    config = {"kind": "retrieval"}
    journal = results.Journal(target, config, fresh=True)
    row = {
        "key": "text:en-01",
        "variant": "text",
        "category": "exact",
        "language_pair": "en-en",
        "status": "ok",
        "answerable": True,
    }
    try:
        journal.append(row)
    finally:
        journal.close()
    with pytest.raises(FileExistsError):
        results.Journal(target, config, fresh=True)
    target.unlink()
    sidecar = target.with_suffix(".json.jsonl")
    saved = sidecar.read_bytes()
    with pytest.raises(FileExistsError):
        results.Journal(target, config, fresh=True)
    assert not target.exists()
    assert sidecar.read_bytes() == saved
    resumed = results.Journal(target, config)
    try:
        assert resumed.done == {"text:en-01"}
        assert resumed.rows == [row]
    finally:
        resumed.close()


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def _commit(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test")
    return _git(root, "rev-parse", "HEAD")


def test_eval_provenance_follows_import_not_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "unrelated").touch()
    caller_commit = _commit(caller)
    monkeypatch.chdir(caller)
    installed = tmp_path / "installed/lib/site-packages/glm"
    module = installed / "evaluate/results.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(results, "__file__", str(module))
    assert results.code_version()["commit"] is None
    stamp = "1" * 40
    (installed / "build-info.json").write_text(f'{{"commit":"{stamp}"}}', encoding="utf-8")
    assert results.code_version()["commit"] == stamp
    assert results.code_version()["dirty"] is None

    checkout = tmp_path / "checkout"
    source = checkout / "server/src/glm/evaluate/results.py"
    source.parent.mkdir(parents=True)
    source.write_text("# original\n", encoding="utf-8")
    actual = _commit(checkout)
    assert actual != caller_commit
    monkeypatch.setattr(results, "__file__", str(source))
    before = results.code_version()
    assert before["commit"] == actual
    assert before["dirty"] is False
    source.write_text("# changed\n", encoding="utf-8")
    after = results.code_version()
    assert after["commit"] == actual
    assert after["dirty"] is True
    assert after["implementation_sha256"] != before["implementation_sha256"]
