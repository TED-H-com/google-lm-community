"""Disposable, local-only Studio smoke with real glm serve + glm worker processes.

Run: uv --directory server run python ../dev/studio-demo.py
Uses only GLM_TEST_ADMIN_* and the assigned GLM_PORT; always drops its own schema.
"""

import asyncio
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

import httpx
import oracledb

from glm.config import Settings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import execute, identifier

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server/tests"))
from isolation_support import isolated_process  # noqa: E402

REPORT = Path(os.getenv("GLM_STUDIO_REPORT_DIR", str(ROOT / ".agent/studio-demo")))
TEXT = (
    "2026 年臺灣研究團隊比較兩條步行路線的樹蔭。😀𠮷野路口的紀錄指出，"
    "遮蔭需要連接步行路線與大眾運輸節點，並保留來源以供查證。\n\n"
    "In 2026 the research team compared shade along two walking routes. "
    "The observations support connecting pedestrian routes with transit stops. "
    "More seasonal observations are needed before generalizing the results."
)


async def main() -> None:
    (ROOT / ".agent").mkdir(exist_ok=True)
    await asyncio.to_thread(REPORT.mkdir, parents=True, exist_ok=True)
    username = "GLMT_" + secrets.token_hex(12).upper()
    secret_key = "GLM_STUDIO_DEMO_PASSWORD_" + secrets.token_hex(4).upper()
    os.environ[secret_key] = secrets.token_urlsafe(32)
    admin = {
        "dsn": os.environ["GLM_TEST_ADMIN_DSN"],
        "user": os.environ["GLM_TEST_ADMIN_USER"],
        "password": os.environ["GLM_TEST_ADMIN_PASSWORD"],
    }
    config = DatabaseConfig(dsn=admin["dsn"], user=username, password_env=secret_key)
    registry = None
    processes: list[asyncio.subprocess.Process] = []
    logs = []
    created = False
    with (
        tempfile.TemporaryDirectory(dir=ROOT / ".agent", prefix="studio-live-") as scratch,
        isolated_process(Path(scratch) / "config"),
    ):
        temporary = Path(scratch)
        databases = temporary / "databases.toml"
        databases.write_text(
            f'[databases.studio]\ndsn="{config.dsn}"\nuser="{username}"\n'
            f'password_env="{secret_key}"\nquota_gb=20\n'
        )
        models = temporary / "models.toml"
        models.write_text(
            '[defaults]\nfast="fake"\nchat="fake"\n[profiles.fake]\nprovider="fake"\n'
            '[speech.profiles.tones]\nprovider="fake"\n'
        )
        try:
            await bootstrap(config, admin["user"], admin["password"])
            created = True
            registry = DatabaseRegistry(Settings(databases_file=databases, auth_disabled=True))
            await initialize(registry, "studio", "Studio · 雙語實機驗證", "fake")
            port = int(os.environ["GLM_PORT"])
            base = f"http://127.0.0.1:{port}"
            env = {
                **os.environ,
                "GLM_DATABASES_FILE": str(databases),
                "GLM_MODELS_FILE": str(models),
                "GLM_AUTH_DISABLED": "1",
                "GLM_HOST": "127.0.0.1",
                "GLM_PUBLIC_URL": base,
                "GLM_WEB_DIST": str(ROOT / "web/dist"),
                "GLM_SPOOL_DIR": str(temporary / "spool"),
            }
            for command in ["serve", "worker"]:
                log = (ROOT / f".agent/studio-demo-{command}.log").open("w")
                logs.append(log)
                processes.append(
                    await asyncio.create_subprocess_exec(
                        str(Path(sys.executable).parent / "glm"),
                        command,
                        env=env,
                        stdout=log,
                        stderr=log,
                    )
                )
            async with httpx.AsyncClient(base_url=base, timeout=30) as client:
                for _ in range(100):
                    if any(p.returncode is not None for p in processes):
                        raise RuntimeError("Demo process exited before readiness")
                    try:
                        if (await client.get("/api/v1/health")).is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise TimeoutError("Demo server did not start")
                result = await client.post(
                    "/api/v1/notebooks/studio/sources",
                    json={
                        "kind": "text",
                        "title": "臺灣步行研究 · Taiwan field study",
                        "text": TEXT,
                    },
                )
                result.raise_for_status()
                source_id = result.json()["source"]["id"]
                for _ in range(300):
                    source = await client.get(f"/api/v1/notebooks/studio/sources/{source_id}")
                    if source.json()["status"] == "ready":
                        break
                    await asyncio.sleep(0.2)
                else:
                    raise TimeoutError("Source did not ingest")
                artifacts = []
                for kind in ["briefing", "mind_map", "audio_overview"]:
                    result = await client.post(
                        "/api/v1/notebooks/studio/artifacts",
                        json={
                            "kind": kind,
                            "language": "zh-Hant",
                            "parameters": {
                                "speech_profile": "tones" if kind == "audio_overview" else None,
                                "length": "short",
                                "focus": "臺灣步行研究與證據",
                            },
                        },
                    )
                    result.raise_for_status()
                    aid = result.json()["id"]
                    for _ in range(600):
                        response = await client.get(f"/api/v1/notebooks/studio/artifacts/{aid}")
                        artifact = response.json()
                        if artifact["state"] == "ready":
                            break
                        if artifact["state"] == "failed":
                            raise RuntimeError(artifact["last_error"])
                        await asyncio.sleep(0.2)
                    else:
                        raise TimeoutError("Artifact generation did not finish")
                    for citation in artifact["citations"]:
                        passage = await client.get(
                            f"/api/v1/notebooks/studio/sources/{citation['source_id']}/content",
                            params={
                                "version": citation["version"],
                                "start": citation["char_start"],
                                "end": citation["char_end"],
                            },
                        )
                        assert passage.json()["text"] == citation["quote"]
                    if kind == "audio_overview":
                        download = await client.get(
                            f"/api/v1/notebooks/studio/artifacts/{aid}/audio"
                        )
                        download.raise_for_status()
                        (REPORT / "demo-overview.mp3").write_bytes(download.content)
                        assert len(download.content) == artifact["content"]["audio"]["bytes"]
                    (REPORT / f"demo-{kind}.json").write_text(
                        json.dumps(artifact, ensure_ascii=False, indent=2)
                    )
                    artifacts.append(
                        {
                            "kind": kind,
                            "id": aid,
                            "citations": len(artifact["citations"]),
                            "audio": artifact["content"].get("audio"),
                            "accounting": artifact["accounting"],
                        }
                    )

                async def cli(*arguments: str) -> dict:
                    process = await asyncio.create_subprocess_exec(
                        str(Path(sys.executable).parent / "glm"),
                        "studio",
                        *arguments,
                        env=env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    processes.append(process)
                    stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
                    if process.returncode:
                        raise RuntimeError(stderr.decode())
                    return json.loads(stdout)

                assert len((await cli("kinds"))["items"]) == 10
                listed = await cli("list", "studio")
                assert len(listed["items"]) == 3
                shown = await cli("show", "studio", artifacts[0]["id"])
                assert shown["state"] == "ready"
                exported = await cli(
                    "export", "studio", artifacts[0]["id"], str(REPORT / "demo-briefing.md")
                )
                assert exported["bytes"] > 0
                queued = await cli("make", "studio", "faq", "--language", "zh-Hant")
                assert queued["kind"] == "faq" and queued["job_id"]
                print("CLI: kinds, make, list, show and export passed against Oracle.")
                browser = await asyncio.create_subprocess_exec(
                    "node",
                    str(ROOT / "dev/studio-demo-browser.mjs"),
                    env={**env, "GLM_LIVE_URL": base, "GLM_SHOTS_DIR": str(REPORT / "shots")},
                )
                processes.append(browser)
                if await asyncio.wait_for(browser.wait(), 60):
                    raise RuntimeError("Production browser verification failed")
                summary = {
                    "chat_provider": "fake",
                    "speech_provider": "fake",
                    "artifacts": artifacts,
                }
                (REPORT / "demo-results.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2)
                )
                print(
                    json.dumps(
                        {
                            "artifacts": [
                                {"kind": a["kind"], "citations": a["citations"]} for a in artifacts
                            ],
                            "duration_seconds": artifacts[-1]["audio"]["duration"],
                            "audio_bytes": artifacts[-1]["audio"]["bytes"],
                            "speech_provider": "fake",
                        }
                    )
                )
        finally:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            for process in processes:
                try:
                    await asyncio.wait_for(process.wait(), 25)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            for log in logs:
                log.close()
            if registry:
                await registry.close()
            if created:
                async with oracledb.connect_async(**admin) as conn:
                    await execute(conn, f"drop user {identifier(username)} cascade")
            os.environ.pop(secret_key, None)
            print("Stopped demo processes and dropped only the owned GLMT_ schema.")


if __name__ == "__main__":
    asyncio.run(main())
