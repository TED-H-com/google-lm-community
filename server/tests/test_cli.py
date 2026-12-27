import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from conftest import Sandbox


async def invoke(db: Sandbox, *args: str) -> Any:
    env = {**os.environ, "GLM_DATABASES_FILE": str(db.path)}
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("glm")),
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    text = stdout.decode().strip()
    return json.loads(text) if text[:1] in {"{", "["} else text


async def test_refresh_language_help_explains_preview(db: Sandbox) -> None:
    help_text = await invoke(db, "source", "refresh-language", "--help")
    description = " ".join(help_text.split())
    assert "Preview: off by default." in description
    assert "GLM_ANSWER_BILINGUAL_PREVIEW=true" in description


async def test_cli_tokens_and_management(db: Sandbox) -> None:
    listed = await invoke(db, "db", "list")
    assert listed[0]["state"] == "ready"
    assert await invoke(db, "db", "migrate", "test") == {"test": []}
    assert await invoke(db, "db", "migrate", "--all") == "test: up to date"
    assert (await invoke(db, "db", "check", "test"))["checks"]["connectivity"]
    assert (await invoke(db, "db", "stats", "test"))["quota_bytes"] == 20 * 1024**3
    issued = await invoke(db, "token", "create", "test", "--name", "CLI", "--scope", "read")
    assert len(issued["token"]) >= 48
    listed = await invoke(db, "token", "list", "test")
    assert listed["items"][0]["id"] == issued["record"]["id"]
    assert "token_hash" not in json.dumps(listed)
    revoked = await invoke(db, "token", "revoke", "test", issued["record"]["id"])
    assert revoked["revoked_at"]


async def test_retention_cli_preserves_policy_when_disabled(db: Sandbox) -> None:
    preview = await invoke(db, "maintenance", "jobs", "test")
    assert preview["applied"] is False and preview["deleted"] == 0
    enabled = await invoke(
        db,
        "maintenance",
        "jobs",
        "test",
        "--enable",
        "--success-days",
        "180",
        "--failed-days",
        "365",
    )
    assert enabled["schedule"]["enabled"] is True
    assert enabled["schedule"]["spec"]["interval_seconds"] == 3600
    disabled = await invoke(db, "maintenance", "jobs", "test", "--disable")
    assert disabled["schedule"]["enabled"] is False
    assert disabled["schedule"]["payload"] == {"success_days": 180, "failed_days": 365}
    assert disabled["applied"] is False and disabled["deleted"] == 0
