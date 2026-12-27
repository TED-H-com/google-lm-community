"""Use rclone's real local backend and an isolated directory. No cloud accounts required."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "import_sources.py"
SPEC = importlib.util.spec_from_file_location("import_sources", SCRIPT)
assert SPEC and SPEC.loader
importer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(importer)


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    if not shutil.which("rclone"):
        pytest.skip("Install rclone to exercise local imports")
    for key in list(os.environ):
        if key.startswith("RCLONE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("RCLONE_CONFIG", os.devnull)
    monkeypatch.setenv("RCLONE_CONFIG_SAMPLE_TYPE", "local")
    source = tmp_path / "研究"
    source.mkdir()
    (source / "report.txt").write_text("original report")
    (source / "資料.md").write_text("訪談記錄")
    (source / "literal*.md").write_text("selected")
    (source / "literal-other.md").write_text("not selected")
    (source / ".private.md").write_text("private")
    (source / "data.env").write_text("private")
    (source / "nested").mkdir()
    (source / "nested" / "another.pdf").write_text("private")
    (source / "link.md").symlink_to(source / ".private.md")
    return f"sample:{source}"


def test_preview_and_exact_download(folder: str) -> None:
    command = [sys.executable, str(SCRIPT), "welcome", folder, "--provenance", "derived"]
    preview = subprocess.run(command, capture_output=True, text=True, check=True)
    assert set(json.loads(preview.stdout)["preview"]) == {
        "literal*.md",
        "literal-other.md",
        "資料.md",
        "report.txt",
    }
    # Download a literal wildcard filename, then confirm the same scope for a local path.
    assert importer.read_rclone(folder, "literal*.md") == b"selected"
    assert importer.read_rclone(folder.split(":", 1)[1], "資料.md").decode() == "訪談記錄"
    assert subprocess.run([*command, "--apply"], capture_output=True).returncode != 0


def test_scope_and_limits(folder: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ["missing.txt", "link.md", ".private.md", "nested/another.pdf", "data.env"]:
        with pytest.raises(importer.Refused):
            importer.select(folder, [name])
    monkeypatch.setattr(importer, "MAX_FILE", 3)
    with pytest.raises(importer.Refused):
        importer.read_rclone(folder, "report.txt")
    with pytest.raises(importer.Refused):
        importer.select(folder, ["report.txt"])


def test_ambiguous_drive_export(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = {"Name": "Report.docx", "Path": "Report.docx", "Size": -1}
    monkeypatch.setattr(importer, "read_rclone", lambda *_: json.dumps([doc, doc]).encode())
    with pytest.raises(importer.Refused):
        importer.select("sample:Research", ["Report.docx"])


@pytest.mark.parametrize(
    "value",
    [
        "sample:",
        "sample:archive/../secret",
        "sample:archive\nother",
        ":http,url=bad:folder",
        "drive,team_drive=x:folder",
        "s3:bucket/../../elsewhere",
        "https://example.org/a",
    ],
)
def test_refuses_inline_config_and_unsafe_folders(value: str) -> None:
    with pytest.raises(importer.Refused):
        importer.folder_id(value)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "http://127.0.0.1@invalid.test",
        "https://name:pass@host",
        "http://127.0.0.1.invalid.test",
        "https://example.org/redirect",
    ],
)
def test_refuses_unsafe_publish_targets(url: str) -> None:
    with pytest.raises(importer.Refused):
        importer.endpoint(url, "welcome")


def test_token_permissions_and_scope(tmp_path: Path) -> None:
    path = tmp_path / "import.json"
    path.write_text(json.dumps({"token": "glmi_" + "a" * 64}))
    path.chmod(0o644)
    with pytest.raises(importer.Refused):
        importer.read_token(path)
    path.chmod(0o600)
    assert importer.read_token(path).startswith("glmi_")
    path.write_text(json.dumps({"token": "x" * 64}))
    with pytest.raises(importer.Refused):
        importer.read_token(path)
