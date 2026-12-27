"""Synthetic archive interoperability tests, with no database or private configuration."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from glm.archive.codec import STREAMED
from glm.archive.container import ArchiveWriter
from glm.archive.crypto import KdfCost
from glm.archive.errors import ArchiveTooLarge, WrongPassphrase

SCRIPT = Path(__file__).resolve().parents[1] / "read_notebook.py"
SPEC = importlib.util.spec_from_file_location("read_notebook", SCRIPT)
assert SPEC and SPEC.loader
reader = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = reader
SPEC.loader.exec_module(reader)

CURRENT = "𠮷😀前言。Shade in 臺灣 is cool. Shade makes paths comfortable."
SECRET = "synthetic-only-archive-password"


def archive(path: Path, *, secret: str | None = None, text: str = CURRENT) -> Path:
    source_columns = [
        ("ID", "text"),
        ("TITLE", "text"),
        ("PROVENANCE", "text"),
        ("CURRENT_VERSION", "number"),
        ("STATUS", "text"),
        ("ENABLED", "number"),
        ("DELETED_AT", "timestamp_tz"),
    ]
    version_columns = [
        ("SOURCE_ID", "text"),
        ("VERSION", "number"),
        ("OTHER_LOB", "blob"),
        ("TEXT_CONTENT", "clob"),
    ]
    writer = ArchiveWriter(secret, KdfCost(memory_kib=8192, iterations=1, lanes=1))
    writer.header(
        {
            "format": "google-lm-notebook-archive",
            "format_version": 1,
            "notebook": {"title": "Synthetic 臺灣 notebook"},
            # Deliberately reverse dependency order: metadata is gathered separately.
            "tables": [
                {"name": name, "columns": [{"name": col, "kind": kind} for col, kind in columns]}
                for name, columns in [
                    ("SOURCE_VERSIONS", version_columns),
                    ("SOURCES", source_columns),
                    ("PRIVATE_SETTINGS", [("SECRET", "text")]),
                ]
            ],
        }
    )
    writer.begin_table("SOURCE_VERSIONS", [kind for _, kind in version_columns])
    for source_id, version, content in [
        ("original", 1, "Old Shade in 臺灣"),
        ("original", 2, text),
        ("derived", 1, "Derived Shade in 臺灣"),
        ("disabled", 1, "Disabled Shade"),
        ("deleted", 1, "Deleted Shade"),
        ("pending", 1, "Pending Shade"),
    ]:
        writer.row([source_id, version, STREAMED, STREAMED])
        writer.lob_chunk(b"synthetic ignored binary")
        writer.lob_end()
        encoded = content.encode()
        for start in range(0, len(encoded), 7):
            writer.lob_chunk(encoded[start : start + 7])
        writer.lob_end()
    writer.end_table()
    writer.begin_table("SOURCES", [kind for _, kind in source_columns])
    for identity, provenance, version, enabled, deleted, status in [
        ("original", "original", 2, 1, None, "ready"),
        ("derived", "derived", 1, 1, None, "ready"),
        ("disabled", "original", 1, 0, None, "ready"),
        ("deleted", "original", 1, 1, "2026-12-27T00:00:00Z", "ready"),
        ("pending", "original", 1, 1, None, "pending"),
    ]:
        writer.row([identity, "合成 " + identity, provenance, version, status, enabled, deleted])
    writer.end_table()
    writer.begin_table("PRIVATE_SETTINGS", ["text"])
    writer.row(["synthetic-setting-never-output"])
    writer.end_table()
    writer.finish({})
    path.write_bytes(writer.take())
    return path


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in os.environ:
        if key.startswith("GLM_"):
            monkeypatch.delenv(key)


def test_current_originals_and_exact_unicode_ranges(tmp_path: Path) -> None:
    path = archive(tmp_path / "sample.glma")
    result = reader.search_archive(path, "shade", limit=1)
    assert result["verified"] and result["total_matches"] == 2 and result["truncated"]
    (hit,) = result["items"]
    assert hit["source_id"] == "original" and hit["version"] == 2
    assert hit["provenance"] == "original" and hit["independent_evidence"]
    assert hit["char_start"] == CURRENT.index("Shade")
    assert CURRENT[hit["char_start"] : hit["char_end"]] == hit["quote"] == "Shade"
    assert CURRENT[hit["snippet_start"] : hit["snippet_end"]] == hit["snippet"]
    chinese = reader.search_archive(path, "臺灣")["items"][0]
    assert CURRENT[chinese["char_start"] : chinese["char_end"]] == "臺灣"
    assert reader.search_archive(path, "shade", case_sensitive=True)["items"] == []
    assert "synthetic-setting-never-output" not in json.dumps(result)


def test_history_and_derived_are_explicit(tmp_path: Path) -> None:
    path = archive(tmp_path / "sample.glma")
    result = reader.search_archive(path, "Shade", all_versions=True, include_derived=True)
    assert {(x["source_id"], x["version"]) for x in result["items"]} == {
        ("original", 1),
        ("original", 2),
        ("derived", 1),
    }
    derived = next(x for x in result["items"] if x["provenance"] == "derived")
    assert derived["independent_evidence"] is False


def test_passphrase_interoperability_and_wrong_password(tmp_path: Path) -> None:
    path = archive(tmp_path / "encrypted.glma", secret=SECRET)
    secret_file = tmp_path / "password"
    secret_file.write_text(SECRET + "\nignored second line")
    assert reader.search_archive(path, "臺灣", passphrase_file=secret_file)["verified"]
    secret_file.write_text("different-synthetic-password")
    with pytest.raises(WrongPassphrase):
        reader.search_archive(path, "臺灣", passphrase_file=secret_file)


@pytest.mark.parametrize("corruption", ["checksum", "truncate"])
def test_damage_never_outputs_partial_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], corruption: str
) -> None:
    path = archive(tmp_path / "damaged.glma")
    data = bytearray(path.read_bytes())
    if corruption == "checksum":
        data[-1] ^= 1
    else:
        del data[-20:]
    path.write_bytes(data)
    assert reader.main([str(path), "Shade"]) == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert "archive_" in output.err
    assert "Shade" not in output.err and str(path) not in output.err


def test_limits_refuse_instead_of_partial_search(tmp_path: Path) -> None:
    path = archive(tmp_path / "sample.glma")
    with pytest.raises(ArchiveTooLarge):
        reader.search_archive(path, "Shade", limits=reader.Limits(document_bytes=10))
    with pytest.raises(ArchiveTooLarge):
        reader.search_archive(path, "Shade", limits=reader.Limits(archive_bytes=1))
    encrypted = archive(tmp_path / "encrypted.glma", secret=SECRET)
    with pytest.raises(ArchiveTooLarge):
        reader.search_archive(encrypted, "Shade", limits=reader.Limits(kdf_memory_kib=1))


def test_literal_metacharacters_and_empty_query(tmp_path: Path) -> None:
    path = archive(tmp_path / "sample.glma", text="Literal [.*] 臺灣")
    assert reader.search_archive(path, "[.*]")["items"][0]["quote"] == "[.*]"
    with pytest.raises(ValueError):
        reader.search_archive(path, " ")


def test_second_pass_is_verified_even_after_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = archive(tmp_path / "changed.glma")
    real_sources = reader._sources

    def change_after_metadata(*args):
        result = real_sources(*args)
        data = bytearray(path.read_bytes())
        data[-1] ^= 1
        path.write_bytes(data)
        return result

    monkeypatch.setattr(reader, "_sources", change_after_metadata)
    assert reader.main([str(path), "Shade", "--limit", "1"]) == 3
    assert capsys.readouterr().out == ""


def test_process_does_not_import_database_or_read_config(tmp_path: Path) -> None:
    path = archive(tmp_path / "sample.glma")
    config = tmp_path / "private-config"
    config.mkdir()
    (config / "databases.toml").write_text("invalid sentinel; never read this")
    probe = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('reader', sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert module.search_archive(Path(sys.argv[2]), '臺灣')['verified']
for name in sys.modules:
    assert name != 'oracledb' and not name.startswith(('glm.db', 'glm.store', 'glm.llm'))
print('offline-ok')
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(SCRIPT), str(path)],
        check=True,
        text=True,
        capture_output=True,
        env={**os.environ, "GLM_CONFIG_DIR": str(config), "HOME": str(tmp_path)},
    )
    assert result.stdout.strip() == "offline-ok"
