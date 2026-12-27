"""Bounded local acceptance run, with real glm serve/worker and an owned Oracle schema.

Run: uv --directory server run python ../dev/learn-smoke.py [--report-dir DIR]
Only local HTTP and the configured test Oracle are contacted. All processes and
schema state are removed in finally; the report contains no credentials.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
import oracledb

from glm.config import Settings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import execute, identifier

ROOT = Path(__file__).resolve().parents[1]
# Reuse the small, original local HTTP fixture; never external reference code.
sys.path.insert(0, str(ROOT / "server/tests"))
from ingest_support import http_peer  # noqa: E402
from isolation_support import isolated_process  # noqa: E402


def report_directory(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--report-dir",
        default=None,
        help="Directory for logs and LIVE.json (or set GLM_LEARN_SMOKE_REPORT_DIR).",
    )
    args = parser.parse_args(argv)
    chosen = args.report_dir or os.environ.get("GLM_LEARN_SMOKE_REPORT_DIR")
    if chosen:
        return Path(chosen).expanduser()
    return Path.home() / ".cache" / "google-lm" / "learn-smoke"


async def main() -> None:
    output = report_directory()
    await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True)
    name = "GLMT_" + secrets.token_hex(12).upper()
    key = "GLM_LEARN_SMOKE_PASSWORD_" + secrets.token_hex(4).upper()
    os.environ[key] = secrets.token_urlsafe(32)
    cfg = DatabaseConfig(dsn=os.environ["GLM_TEST_ADMIN_DSN"], user=name, password_env=key)
    admin = dict(
        dsn=cfg.dsn,
        user=os.environ["GLM_TEST_ADMIN_USER"],
        password=os.environ["GLM_TEST_ADMIN_PASSWORD"],
    )
    scratch_root = Path.home() / "agent-work/tmp/pytest"
    scratch_root.mkdir(parents=True, exist_ok=True)
    processes: list[asyncio.subprocess.Process] = []
    logs: list[Any] = []
    registry = None
    created = False
    report: dict[str, Any] = {}
    page = {"text": "Urban shade supports comfortable walking. 😀𠮷", "etag": '"v1"'}
    base = ""

    def peer(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        if path == "/feed":
            return (
                200,
                {"Content-Type": "application/feed+json"},
                json.dumps(
                    {
                        "items": [
                            {
                                "url": base + "/article",
                                "title": "New street shade survey",
                                "summary": "Shade and walking.",
                            }
                        ]
                    }
                ).encode(),
            )
        if path == "/page":
            if headers.get("if-none-match") == page["etag"]:
                return 304, {}, b""
            return (
                200,
                {"Content-Type": "text/html", "ETag": page["etag"]},
                f"<html><body><article><p>{page['text']}</p></article></body></html>".encode(),
            )
        if path == "/manual":
            return (
                200,
                {"Content-Type": "text/plain"},
                b"The ZX741 calibration interval is every 90 days.",
            )
        return (
            200,
            {"Content-Type": "text/plain"},
            b"Street shade reduces pedestrian heat exposure.",
        )

    with (
        tempfile.TemporaryDirectory(prefix="learn-smoke-", dir=scratch_root) as scratch,
        isolated_process(Path(scratch) / "config"),
    ):
        path = Path(scratch) / "databases.toml"
        path.write_text(f'[databases.live]\ndsn="{cfg.dsn}"\nuser="{name}"\npassword_env="{key}"\n')
        models = Path(scratch) / "models.toml"
        models.write_text(
            '[profiles.fake]\nprovider="fake"\n[defaults]\nfast="fake"\nchat="fake"\n'
        )
        try:
            await bootstrap(cfg, admin["user"], admin["password"])
            created = True
            registry = DatabaseRegistry(Settings(databases_file=path, auth_disabled=True))
            await initialize(registry, "live", "Daily learning · 每日學習", "fake")
            async with http_peer(peer) as base:
                port = int(os.environ["GLM_PORT"])
                env = {
                    **os.environ,
                    "GLM_DATABASES_FILE": str(path),
                    "GLM_MODELS_FILE": str(models),
                    "GLM_AUTH_DISABLED": "true",
                    "GLM_ALLOW_PRIVATE_URLS": "true",
                    "GLM_LEARN_SEARCH_PROVIDER": "fake",
                    "GLM_LEARN_FAKE_RESULTS": json.dumps(
                        [
                            {
                                "url": base + "/manual",
                                "title": "ZX741 calibration manual",
                                "snippet": "Calibration interval",
                            }
                        ]
                    ),
                    "GLM_WORKER_POLL_SECONDS": "0.1",
                    "GLM_WORKER_IDLE_SECONDS": "0.2",
                    "GLM_LEASE_SECONDS": "60",
                    "GLM_SPOOL_DIR": str(Path(scratch) / "spool"),
                    "GLM_PUBLIC_URL": f"http://127.0.0.1:{port}",
                }
                binary = str(Path(sys.executable).parent / "glm")
                for command in (["serve", "--host", "127.0.0.1", "--port", str(port)], ["worker"]):
                    log = (output / f"live-{command[0]}.log").open("w")
                    logs.append(log)
                    processes.append(
                        await asyncio.create_subprocess_exec(
                            binary, *command, env=env, stdout=log, stderr=log
                        )
                    )
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}/api/v1", timeout=30
                ) as client:
                    for _ in range(100):
                        try:
                            if (await client.get("/health")).status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.1)
                    else:
                        raise TimeoutError("API did not become ready")
                    prefix = "/notebooks/live"

                    async def api(method: str, suffix: str, data: Any = None) -> Any:
                        response = await client.request(method, prefix + suffix, json=data)
                        response.raise_for_status()
                        return response.json()

                    async def settle() -> None:
                        for _ in range(500):
                            queued = await api("GET", "/jobs?limit=200")
                            pending = [
                                j
                                for j in queued["items"]
                                if j["kind"] != "channel.notify"
                                and j["state"] in {"queued", "running"}
                            ]
                            failed = [j for j in queued["items"] if j["state"] == "failed"]
                            if failed:
                                raise AssertionError(failed)
                            if not pending:
                                return
                            await asyncio.sleep(0.1)
                        raise TimeoutError("Worker did not settle")

                    async def daily(**options: Any) -> dict[str, Any]:
                        await api("POST", "/learn/run", options)
                        await settle()
                        return (await api("GET", "/learn/runs"))["items"][0]

                    await api("PUT", "/learn/settings", {"language": "en", "quality_questions": 3})
                    watched = await api(
                        "POST",
                        "/watches",
                        {
                            "kind": "url",
                            "target": base + "/page",
                            "title": "Shade observations",
                            "auto_accept": True,
                            "relevance_threshold": 0,
                        },
                    )
                    await api("POST", "/watches", {"kind": "feed", "target": base + "/feed"})
                    initial = await daily()
                    candidates = (await api("GET", "/inbox?state=accepted"))["items"]
                    source_id = candidates[0]["source_id"]
                    assert (await api("GET", "/sources/" + source_id))["current_version"] == 1
                    page.update(
                        text="Urban shade should connect walking routes and transit stops. 😀𠮷",
                        etag='"v2"',
                    )
                    refreshed = await daily(watch_id=watched["id"])
                    assert (await api("GET", "/sources/" + source_id))["current_version"] == 2
                    question = "What is the ZX741 calibration interval?"
                    answer = await api("POST", "/ask", {"question": question})
                    assert answer["message"]["evidence"] == "none"
                    gaps_run = await daily()
                    gaps = (await api("GET", "/gaps"))["items"]
                    inbox = (await api("GET", "/inbox"))["items"]
                    suggested = next(i for i in inbox if i["gap_id"] == gaps[0]["id"])
                    await api("POST", "/inbox/" + suggested["id"] + "/accept", {})
                    await settle()
                    resolved = await daily()
                    assert (await api("GET", "/gaps"))["items"][0]["state"] == "resolved"
                    digest = await api("GET", "/learn/digests/" + resolved["digest_source_id"])
                    assert digest["provenance"] == "derived"
                    answered = await api("POST", "/ask", {"question": question})
                    assert answered["message"]["evidence"] == "grounded"
                    # Exercise the required CLI against the same running service/worker.
                    cli = await asyncio.create_subprocess_exec(
                        binary,
                        "learn",
                        "status",
                        "live",
                        env=env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(cli.communicate(), 30)
                    assert cli.returncode == 0, stderr.decode()
                    report["cli_status"] = json.loads(stdout)
                    await api("PUT", "/learn/settings", {"language": "zh-Hant", "pages_fetched": 0})
                    budget = await daily(watch_id=watched["id"])
                    assert (
                        budget["state"] == "budget"
                        and budget["report"]["budget"] == "pages_fetched"
                    )
                    chinese = await api("GET", "/learn/digests/" + budget["digest_source_id"])
                    report.update(
                        {
                            "initial_run": initial,
                            "refreshed_run": refreshed,
                            "gap_run": gaps_run,
                            "resolved_run": resolved,
                            "inbox_before_acceptance": inbox,
                            "gap_after": (await api("GET", "/gaps"))["items"],
                            "digest_english": digest["text"],
                            "digest_chinese": chinese["text"],
                            "quality": (await api("GET", "/quality"))["items"],
                            "budget_run": budget,
                        }
                    )
                    (output / "LIVE.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
                    )
                    print(
                        "Verified: page v1→v2; feed and search inbox; "
                        "gap→accepted source→resolved; "
                        "bilingual derived digests; quality; hard budget; CLI status."
                    )
        finally:
            for process in reversed(processes):
                if process.returncode is None:
                    process.terminate()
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
                    await execute(conn, f"drop user {identifier(name)} cascade")
            os.environ.pop(key, None)
            print("Stopped owned API/worker processes and dropped the disposable Oracle schema.")


if __name__ == "__main__":
    asyncio.run(main())
