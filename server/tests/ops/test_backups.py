# ruff: noqa: F811
"""Scheduled backup contract and an actual notebook restore drill."""

import asyncio
import json
import os
import shlex
from pathlib import Path

import pytest
from archive_support import FAST, fake_profiles, target  # noqa: F401
from conftest import Sandbox
from test_archive_cli_api import seed_small
from typer.testing import CliRunner

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.archive.backup import backup
from glm.archive.restore import restore_file, verify_file
from glm.cli.main import app
from glm.db.sql import rows, transaction
from glm.ops.backups import inspect
from glm.ops.doctor import Doctor
from glm.ops.service import Installation
from glm.store import chat


async def test_timer_command_partial_failure_and_restore_drill(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_small(db)
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    # Put the unreachable notebook first: it must not prevent either later backup.
    db.path.write_text(
        '[databases.offline]\nuser="u"\npassword="p"\ndsn="127.0.0.1:1/FREEPDB1"\n'
        + db.path.read_text()
    )
    directory = tmp_path / "backups"
    config = Path(os.environ["GLM_CONFIG_DIR"])
    inst = Installation(directory=tmp_path / "units", config=config)
    unit = inst.render(backup_dir=directory)["google-lm-backup.service"]
    assert "UnsetEnvironment=GLM_ARCHIVE_PASSPHRASE" in unit
    argv = shlex.split(
        next(line.split("=", 1)[1] for line in unit.splitlines() if line.startswith("ExecStart="))
    )[1:]
    result = await asyncio.to_thread(CliRunner().invoke, app, argv)
    assert result.exit_code == 1, result.output
    items = json.loads(result.stdout)
    assert items[0]["slug"] == "offline" and not items[0]["ok"]
    assert all(item["ok"] for item in items[1:])
    assert "backup failed: offline" in result.stderr
    path = Path(next(item["file"] for item in items if item["slug"] == db.slug))
    manifest = verify_file(path)
    assert manifest["without_credentials"] and not manifest["encrypted"]
    assert await inspect(path, None, 10) == {
        "verified": True,
        "encrypted": False,
        "with_credentials": False,
    }
    restored = await restore_file(
        db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
    )
    assert restored["verification"]["ok"]
    async with db.connection() as source, target.connection() as dest:
        assert await rows(source, "select id, title from sources") == await rows(
            dest, "select id, title from sources"
        )
        async with transaction(dest):
            thread = await chat.create_thread(dest)
    answers = Answers(db.registry, fake_profiles(tmp_path))
    answer = await answers.answer(
        await answers.prepare(
            target.slug, thread.id, MessageRequest(content="Portable notebook archive")
        )
    )
    assert answer.assistant_message.citations

    secret = config / "archive.pass"
    secret.write_text("private-backup-passphrase\n")
    secret.chmod(0o600)
    encrypted = await backup(
        db.registry,
        [db.slug],
        tmp_path / "encrypted",
        passphrase=secret.read_text().strip(),
        settings=FAST,
    )
    encrypted_path = Path(encrypted[0]["file"])
    assert (await inspect(encrypted_path, secret, 10))["with_credentials"] is True
    assert (await inspect(encrypted_path, None, 10))["verified"] is None
    assert (await inspect(encrypted_path, secret, 0.001))["reason"] == "deadline"
    await asyncio.to_thread(path.write_bytes, b"damaged")
    assert (await inspect(path, None, 10))["verified"] is False


async def test_doctor_backup_states(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.settings import OpsSettings

    directory = tmp_path / "backups"
    doctor = Doctor(db.registry.settings, OpsSettings(backup_dir=directory))
    try:
        await doctor.service(notebooks=[db.slug])
        assert any(
            c.notebook == db.slug and c.metrics.get("state") == "no_backup"
            for c in doctor.report.checks
        )
        await backup(db.registry, [db.slug], directory)
        doctor.report.checks.clear()
        await doctor.service(notebooks=[db.slug])
        entry = next(
            c for c in doctor.report.checks if c.id == "service.backup" and c.notebook == db.slug
        )
        assert entry.metrics["verified"] is True
        assert entry.metrics["with_credentials"] is False
    finally:
        await doctor.registry.close()


async def test_owned_backup_unit_result_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.backups import unit_results
    from glm.ops.service import MARKER

    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    (units / "example-backup.service").write_text(MARKER + "[Service]\n")
    # Units of other programs are skipped, including one that cannot be read as text.
    (units / "other-backup.service").write_text("[Service]\n")
    (units / "binary-backup.service").write_bytes(b"\xff\xfe\x00")
    binary = tmp_path / "systemctl"
    binary.write_text('#!/bin/sh\nprintf "exit-code\\n"\n')
    binary.chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert ("example-backup.service", "exit-code") in await unit_results(3)


def test_verifier_subprocess_does_not_import_oracledb(tmp_path: Path) -> None:
    import subprocess
    import sys

    missing = tmp_path / "missing.glma"
    code = (
        "import json, sys; "
        "from glm.ops.backups import main; "
        "sys.argv = ['glm.ops.backups', sys.argv[1], '']; "
        "main(); "
        "print(json.dumps({"
        "'oracledb': 'oracledb' in sys.modules, "
        "'db': any(m == 'glm.db' or m.startswith('glm.db.') for m in sys.modules), "
        "'store': any(m == 'glm.store' or m.startswith('glm.store.') for m in sys.modules), "
        "'api': any(m == 'glm.api' or m.startswith('glm.api.') for m in sys.modules), "
        "'embed': any(m == 'glm.embed' or m.startswith('glm.embed.') for m in sys.modules)"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(missing)],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = proc.stdout.strip().splitlines()
    assert json.loads(lines[0]) == {
        "verified": False,
        "encrypted": None,
        "with_credentials": None,
    }
    assert json.loads(lines[1]) == {
        "oracledb": False,
        "db": False,
        "store": False,
        "api": False,
        "embed": False,
    }
