import asyncio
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
from glm.db.sql import execute, identifier, transaction
from glm.store import jobs, notebook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server/tests"))
from isolation_support import isolated_process  # noqa: E402


async def main():
    (ROOT / ".agent").mkdir(exist_ok=True)
    name = "GLMT_" + secrets.token_hex(12).upper()
    key = "GLM_WEB_SMOKE_PASSWORD_" + secrets.token_hex(4).upper()
    os.environ[key] = secrets.token_urlsafe(32)
    cfg = DatabaseConfig(dsn=os.environ["GLM_TEST_ADMIN_DSN"], user=name, password_env=key)
    admin = dict(
        dsn=os.environ["GLM_TEST_ADMIN_DSN"],
        user=os.environ["GLM_TEST_ADMIN_USER"],
        password=os.environ["GLM_TEST_ADMIN_PASSWORD"],
    )
    process = None
    registry = None
    with (
        tempfile.TemporaryDirectory(dir=ROOT / ".agent", prefix="live-") as scratch,
        isolated_process(Path(scratch) / "config"),
    ):
        path = Path(scratch) / "databases.toml"
        path.write_text(
            f'[databases.live]\ndsn="{cfg.dsn}"\nuser="{name}"\npassword_env="{key}"\nquota_gb=20\n'
        )
        try:
            await bootstrap(cfg, admin["user"], admin["password"])
            registry = DatabaseRegistry(Settings(databases_file=path, auth_disabled=True))
            await initialize(registry, "live", "Live Oracle · 實機驗證", "fake")
            async with registry.connection("live") as conn, transaction(conn):
                await jobs.enqueue(conn, "noop", {"purpose": "web smoke"})
            port = int(os.environ["GLM_PORT"])
            env = {
                **os.environ,
                "GLM_AUTH_DISABLED": "1",
                "GLM_DATABASES_FILE": str(path),
                "GLM_WEB_DIST": str(ROOT / "server/src/glm/web_dist"),
            }
            log = (ROOT / ".agent/live-server.log").open("w")
            process = await asyncio.create_subprocess_exec(
                str(Path(sys.executable).parent / "glm"),
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                env=env,
                stdout=log,
                stderr=log,
            )
            base = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(timeout=1) as client:
                for _ in range(100):
                    if process.returncode is not None:
                        raise RuntimeError("Server exited before readiness")
                    try:
                        response = await client.get(base + "/api/v1/health")
                        if response.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise TimeoutError("Server did not become ready")
            browser = await asyncio.create_subprocess_exec(
                "node",
                "scripts/live-smoke.mjs",
                cwd=ROOT / "web",
                env={
                    **env,
                    "GLM_LIVE_URL": base,
                    "GLM_SHOTS_DIR": os.environ.get(
                        "GLM_SHOTS_DIR",
                        str(Path.home() / ".cache" / "google-lm" / "live-smoke-shots"),
                    ),
                },
            )
            code = await asyncio.wait_for(browser.wait(), 60)
            if code:
                raise RuntimeError(f"Browser smoke failed: {code}")
            async with registry.connection("live") as conn:
                saved = await notebook.get(conn)
                assert (
                    saved
                    and saved.description == "Verified in the production SPA against real Oracle."
                )
            print("Verified browser settings write by reading Oracle directly.")
        finally:
            if process and process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 15)
            if registry:
                await registry.close()
            async with oracledb.connect_async(**admin) as conn:
                await execute(conn, f"drop user {identifier(name)} cascade")
            os.environ.pop(key, None)
            print("Dropped the owned disposable schema and stopped the API server.")


asyncio.run(main())
