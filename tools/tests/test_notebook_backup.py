"""Test the real archive format and rclone file transfer using disk-only test data."""

import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from glm.archive.container import ArchiveWriter
from glm.archive.crypto import KdfCost
from glm.archive.errors import ArchiveNotEncrypted, WrongPassphrase

SCRIPT = Path(__file__).resolve().parents[1] / "notebook_backup.py"
SPEC = importlib.util.spec_from_file_location("notebook_backup", SCRIPT)
assert SPEC and SPEC.loader
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)

PASSPHRASE = "test-only 測試密碼"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("GLM_", "RCLONE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("RCLONE_CONFIG", os.devnull)
    monkeypatch.setenv("RCLONE_CONFIG_DRILL_TYPE", "local")
    monkeypatch.setenv("HOME", str(tmp_path))


def archive(parent: Path, *, password: str | None = PASSPHRASE, clean: bool = True) -> Path:
    writer = ArchiveWriter(password, KdfCost(memory_kib=8192, iterations=1, lanes=1))
    writer.header(
        {
            "format": "google-lm-notebook-archive",
            "format_version": 1,
            "without_credentials": clean,
            "notebook": {"title": "Private notebook"},
            "tables": [],
        }
    )
    writer.finish({})
    path = parent / "private-name.glma"
    path.write_bytes(writer.take())
    return path


@pytest.mark.parametrize("prefix", ["", "drill:"])
def test_round_trip(tmp_path: Path, prefix: str) -> None:
    source = archive(tmp_path)
    folder = tmp_path / "測試 cloud"
    folder.mkdir()
    location = tool.publish(source, prefix + str(folder), tmp_path / "check", PASSPHRASE)
    assert "private-name" not in location
    assert hashlib.sha256(source.read_bytes()).hexdigest() in location
    assert (tmp_path / "check").read_bytes() == source.read_bytes()
    out = tmp_path / "snapshot.glma"
    tool.fetch(location, out, PASSPHRASE)
    assert out.read_bytes() == source.read_bytes()
    assert out.stat().st_mode & 0o777 == 0o600
    with pytest.raises(tool.Refused):
        tool.fetch(location, out, PASSPHRASE)
    assert out.read_bytes() == source.read_bytes()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/",
        "remote:",
        "--conf:dir",
        ":s3:dir",
        "http://x",
        "r:../x",
        "r:x//y",
        "r,x=y:path",
        "r:path\nmore",
        "r:x:y",
    ],
)
def test_reject_connection_strings_and_ambiguous_names(value: str) -> None:
    with pytest.raises(tool.Refused):
        tool.folder(value)


def test_refuse_plaintext_or_credentials_before_upload(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(ArchiveNotEncrypted):
        tool.publish(archive(tmp_path, password=None), str(target), tmp_path / "check", PASSPHRASE)
    with pytest.raises(tool.Refused):
        tool.publish(archive(tmp_path, clean=False), str(target), tmp_path / "check", PASSPHRASE)
    assert list(target.iterdir()) == []


def test_fetch_verifies_before_publish_and_cleans_up(tmp_path: Path) -> None:
    path = archive(tmp_path)
    location = tool.publish(path, str(tmp_path), tmp_path / "check", PASSPHRASE)
    dest = tmp_path / "target.glma"
    before = set(tmp_path.iterdir())
    with pytest.raises(WrongPassphrase):
        tool.fetch(location, dest, "different passphrase")
    Path(location).write_bytes(path.read_bytes()[:-1])
    with pytest.raises(tool.Refused):
        tool.fetch(location, dest, PASSPHRASE)
    assert set(tmp_path.iterdir()) == before


def test_bad_secret_is_never_echoed(tmp_path: Path) -> None:
    key = tmp_path / "secret"
    key.write_text(PASSPHRASE)
    key.chmod(0o644)
    with pytest.raises(tool.Refused):
        tool.secret(key)
    key.chmod(0o600)
    assert tool.secret(key) == PASSPHRASE
    link = tmp_path / "link"
    link.symlink_to(key)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "fetch",
            "x",
            str(tmp_path / "x.glma"),
            "--passphrase-file",
            str(link),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert (
        result.stdout == "" and PASSPHRASE not in result.stderr and str(link) not in result.stderr
    )


def test_named_object_cannot_download_a_directory(tmp_path: Path) -> None:
    path = archive(tmp_path)
    source = tmp_path / ("20261227T000000Z-" + tool.digest(path) + ".glma")
    source.mkdir()
    (source / "other").write_bytes(path.read_bytes())
    with pytest.raises((tool.Refused, subprocess.CalledProcessError)):
        tool.fetch(str(source), tmp_path / "unexpected.glma", PASSPHRASE)
    assert not (tmp_path / "unexpected.glma").exists()
