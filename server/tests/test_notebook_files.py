"""Notebook content written by the CLI is owner-only and does not replace a file."""

import asyncio
import os
import re
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from answer_data import PASSAGES, seed
from conftest import Sandbox
from test_joplin import note
from test_joplin_archive import archive
from typer.testing import CliRunner

from glm.cli.main import app as cli
from glm.db.sql import execute, transaction
from glm.joplin.archive import import_archive
from glm.store import studio
from glm.studio.types import Create

runner = CliRunner()


def _plain(text: str) -> str:
    cleaned = re.sub(r"\x1b\[[0-9;]*m", "", text)
    cleaned = re.sub(r"[│╭╮╯╰─]", " ", cleaned)
    return " ".join(cleaned.split())


async def _invoke(args: list[str]):
    old = os.umask(0o022)
    try:
        return await asyncio.to_thread(runner.invoke, cli, args)
    finally:
        os.umask(old)


async def _ready_artifact(db: Sandbox) -> str:
    async with db.connection() as conn, transaction(conn):
        created = await studio.create(
            conn, Create(kind="briefing", title="Private briefing"), "test"
        )
        await execute(
            conn,
            "update artifacts set state='ready', content=:c where id=:id",
            {
                "id": created["id"],
                "c": {
                    "sections": [
                        {
                            "id": "summary",
                            "units": [{"text": "Private notebook content for the briefing."}],
                        }
                    ]
                },
            },
        )
    return created["id"]


async def _commands(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, list[str]]:
    ident = uuid4().hex
    await import_archive(
        db.registry,
        db.slug,
        archive({f"{ident}.md": note(ident, "Private notebook content for the archive.")}),
    )
    artifact_id = await _ready_artifact(db)
    await seed(db.registry, db.slug, PASSAGES[:1])
    models = tmp_path / "models.toml"
    models.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_MODELS_FILE", str(models))
    return {
        "joplin": ["joplin", "export", db.slug],
        "studio": ["studio", "export", db.slug, artifact_id],
        "ask": ["ask", db.slug, "太陽能板", "--out"],
    }


async def test_notebook_commands_create_owner_only_files_and_refuse_existing(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = await _commands(db, tmp_path, monkeypatch)
    sentinel = b"precious existing report\n"
    observed: dict[str, dict[str, object]] = {}
    for name, args in commands.items():
        path = tmp_path / f"{name}.out"
        created = await _invoke([*args, str(path)])
        if created.exit_code != 0 or not path.is_file():
            observed[name] = {"exit": created.exit_code, "output": created.output[-400:]}
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        path.write_bytes(sentinel)
        again = await _invoke([*args, str(path)])
        observed[name] = {
            "mode": oct(mode),
            "second_exit": again.exit_code,
            "unchanged": path.read_bytes() == sentinel,
        }
    failures = {
        name: item
        for name, item in observed.items()
        if item.get("mode") != oct(0o600)
        or item.get("second_exit") == 0
        or item.get("unchanged") is not True
    }
    assert not failures, failures


async def test_notebook_commands_overwrite_replaces_with_owner_only_mode(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = await _commands(db, tmp_path, monkeypatch)
    sentinel = b"precious existing report\n"
    observed: dict[str, dict[str, object]] = {}
    for name, args in commands.items():
        path = tmp_path / f"{name}-overwrite.out"
        path.write_bytes(sentinel)
        result = await _invoke([*args, str(path), "--overwrite"])
        help_args = ["ask", "--help"] if name == "ask" else [args[0], "export", "--help"]
        text = _plain((await _invoke(help_args)).output)
        observed[name] = {
            "exit": result.exit_code,
            "mode": oct(stat.S_IMODE(path.stat().st_mode)) if path.is_file() else None,
            "replaced": path.is_file() and path.read_bytes() != sentinel,
            "help_en": "Replace an existing destination file" in text,
            "help_zh": "覆寫既有目的地檔案" in text,
        }
    failures = {
        name: item
        for name, item in observed.items()
        if item.get("exit") != 0
        or item.get("mode") != oct(0o600)
        or item.get("replaced") is not True
        or item.get("help_en") is not True
        or item.get("help_zh") is not True
    }
    assert not failures, failures
