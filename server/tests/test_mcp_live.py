"""Opt-in real CLI integration; never reads or changes the person's Codex configuration."""

import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest
from test_mcp import external as external


@pytest.mark.live
async def test_codex_stdio_notebook(external, tmp_path: Path) -> None:
    if os.getenv("GLM_RUN_LIVE_MCP") != "1":
        pytest.skip("Requires explicit GLM_RUN_LIVE_MCP=1 authorization for a real model call")
    binary = shutil.which("codex")
    auth_file = os.getenv("GLM_LIVE_CODEX_AUTH")
    if not binary or not auth_file or not await asyncio.to_thread(Path(auth_file).is_file):
        pytest.skip(
            "Provide codex and a dedicated GLM_LIVE_CODEX_AUTH; real user config is untouched"
        )
    db, _, _, _, _, _ = external
    isolated = tmp_path / "codex-config"
    isolated.mkdir(mode=0o700)
    auth = isolated / "auth.json"
    shutil.copyfile(auth_file, auth)
    auth.chmod(0o600)
    working = tmp_path / "codex-working"
    working.mkdir()
    env = {
        **os.environ,
        "CODEX_HOME": str(isolated),
        "GLM_DATABASES_FILE": str(db.path),
    }

    async def command(*args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            cwd=working,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 180)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        assert proc.returncode == 0, stderr.decode()[-2000:]
        return stdout.decode()

    try:
        await command(
            "mcp",
            "add",
            "google-lm",
            "--",
            sys.executable,
            "-c",
            "from glm.cli.main import app; app()",
            "mcp",
            "--notebook",
            "test",
            "--read-only",
        )
        answer = await command(
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "Use the google-lm MCP ask tool to answer: 太陽能板如何發電？ "
            "Return its cited answer, including [n] markers. Do not use other tools.",
        )
        assert "[1]" in answer and "太陽能" in answer
    finally:
        auth.unlink(missing_ok=True)


DOCUMENTS = [
    (
        "Kestrel Observatory",
        "# Kestrel Observatory\n\nThe Kestrel Observatory sits on a ridge above Hualien. Its main "
        "telescope mirror is 3.7 metres wide and was polished in Tainan in 1987. Visitors may "
        "tour the dome on the first Saturday of each month.\n",
    ),
    (
        "Harbour tides",
        "# Harbour tides\n\nThe old harbour floods twice a day. Spring tides reach 2.1 metres "
        "above the quay; neap tides stay below one metre.\n",
    ),
    (
        "茶園筆記",
        "# 茶園筆記\n\n山上的茶園每年四月採收春茶，十月採收冬茶。茶農以手工揉捻茶葉。\n",
    ),
]


@pytest.mark.live
async def test_claude_code_uses_the_notebook(db, tmp_path: Path, monkeypatch) -> None:
    """What the reviewer did by hand: Claude Code as an MCP client of /mcp/{notebook}."""
    import json
    import time

    from test_answer_disconnect import listening

    from glm.answer.service import Answers
    from glm.api.app import create_app
    from glm.db.sql import transaction
    from glm.dto import SourceCreate, TokenCreate
    from glm.ingest.service import create
    from glm.jobs.worker import Worker
    from glm.llm.profiles import Profiles
    from glm.store import tokens

    if os.getenv("GLM_RUN_LIVE_MCP") != "1":
        pytest.skip("Requires explicit GLM_RUN_LIVE_MCP=1 authorization for a real model call")
    binary = shutil.which("claude")
    if not binary:
        pytest.skip("Requires the signed-in claude command line tool")
    models = os.getenv("GLM_MODELS_FILE")
    if models:
        monkeypatch.setenv("GLM_MODELS_FILE", models)
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="claude-code", scopes=["read"]))
        for title, text in DOCUMENTS:
            await create(
                conn,
                SourceCreate(kind="text", title=title, media_type="text/markdown"),
                text.encode(),
            )
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles())
    async with listening(app) as port:
        config = tmp_path / "mcp.json"
        config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "notebook": {
                            "type": "http",
                            "url": f"http://127.0.0.1:{port}/mcp/test",
                            "headers": {"Authorization": f"Bearer {token.token}"},
                        }
                    }
                }
            )
        )
        working = tmp_path / "working"
        working.mkdir()
        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            binary,
            "-p",
            "How wide is the main telescope mirror of the Kestrel Observatory? Answer from "
            "the notebook only, and cite where you found it.",
            "--model",
            "haiku",
            "--mcp-config",
            str(config),
            "--strict-mcp-config",
            "--tools",
            "",
            "--allowedTools",
            "mcp__notebook",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            cwd=working,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 240)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
    elapsed = time.perf_counter() - started
    assert proc.returncode == 0, stderr.decode()[-2000:]
    events = [json.loads(line) for line in stdout.decode().splitlines() if line.startswith("{")]
    calls = [
        part["name"]
        for event in events
        if event.get("type") == "assistant"
        for part in event["message"].get("content", [])
        if part.get("type") == "tool_use"
    ]
    answer = next(e["result"] for e in events if e.get("type") == "result")
    print("CLAUDE_CODE tools:", calls, flush=True)
    print(f"CLAUDE_CODE answer ({elapsed:.1f} s):", answer, flush=True)
    assert any(name.startswith("mcp__notebook__") for name in calls), calls
    assert "3.7" in answer
