"""Opt-in, local Codex profile acceptance; no cloud administration or external sources."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from answer_data import seed
from conftest import Sandbox

from glm.llm.profiles import Profiles
from glm.store import chat


@pytest.mark.live
async def test_live_codex_page_cli(db: Sandbox, tmp_path: Path):
    destination = os.getenv("GLM_PAGES_RUN_DIR")
    if not destination:
        pytest.skip("Set GLM_PAGES_RUN_DIR to retain the acceptance HTML and message")
    profiles = Profiles()
    profiles.load()
    name = next(
        (n for n, p in profiles.profiles.items() if p.provider == "cli" and p.runner == "codex"),
        None,
    )
    if not name or not (await profiles.info(name, profiles.profiles[name])).available:
        pytest.skip("A logged-in Codex CLI profile is required")
    await seed(
        db.registry,
        db.slug,
        [
            (
                "Shade observations",
                "Trees shade walking routes. Shelters shade fixed waiting areas. "
                "Trees need soil space and regular care. Shelters cover less of the walking route. "
                "These observations do not measure temperature effects. 🌿𠮷",
            ),
            (
                "Field method",
                "Map the route, identify exposed stops, then observe on site. "
                "Repeat in different seasons. No cost estimates were recorded.",
            ),
        ],
    )
    path = Path(destination) / "live-page.html"
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("glm")),
        "ask",
        db.slug,
        "Compare street trees and shelters for an urban walking route. Include a compact "
        "comparison table, a three-step field-check flow diagram, and the evidence gaps.",
        "--model",
        name,
        "--format",
        "page",
        "--out",
        str(path),
        "--json",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(240):
            stdout, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    assert process.returncode == 0, stderr.decode()
    message = json.loads(stdout)["message"]
    async with db.connection() as conn:
        stored = await chat.get_message(conn, message["id"])
        trace = await chat.get_trace(conn, stored.id)
    await asyncio.to_thread(
        (Path(destination) / "live-page.json").write_text,
        json.dumps(
            {"message": stored.model_dump(mode="json"), "trace": trace},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    assert stored.format == "page" and stored.citations
    assert path.read_text().startswith("<!doctype html>")
