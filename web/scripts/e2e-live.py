"""One local-only run: real Oracle, real API/worker, fake models, production browser tests."""

import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import sys
import tempfile
from collections.abc import Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import oracledb
import psutil
from reportlab.pdfgen.canvas import Canvas

from glm.config import Settings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import error_code, execute, identifier
from glm.ops.supervisor import terminate

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server/tests"))
from isolation_support import isolated_process  # noqa: E402


def reserve_port() -> int:
    with socket.socket() as reservation:
        # Match the API listener: a previous run's TIME_WAIT is reusable, while
        # an actual listening socket still makes bind fail with EADDRINUSE.
        reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reservation.bind(("127.0.0.1", int(os.environ.get("GLM_PORT", "0"))))
        return reservation.getsockname()[1]


def preserve_failure(scratch: Path, stage: str) -> None:
    artifacts = scratch / "playwright-live"
    if artifacts.exists():
        destination = ROOT / ".agent" / "live-failures" / f"{scratch.name}-{stage}"
        destination.mkdir(parents=True, mode=0o700, exist_ok=True)
        shutil.copytree(artifacts, destination, dirs_exist_ok=True)
        print(f"Retained live browser failure artifacts: {destination}", flush=True)


async def finish(cleanup: Coroutine[Any, Any, None]) -> None:
    """A first cancellation during normal teardown must also wait for cleanup."""
    task = asyncio.create_task(cleanup)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def stop(process: asyncio.subprocess.Process) -> None:
    # terminate always signals the group, even when the leader has exited.
    # Installed glm up has 5 s to drain plus 5 s of supervisor grace.
    await finish(terminate(process, grace=20))


async def start(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
    # Cancellation after fork but before asyncio returns the process would
    # otherwise strand a new session outside the caller's try/finally.
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(*args, start_new_session=True, **kwargs)
    )
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        await stop(await spawn)
        raise


def reap_installed_children(scratch: Path) -> None:
    """serve and worker start their own sessions but inherit up's unique cwd."""
    owned = str(scratch.resolve())

    def remaining() -> list[psutil.Process]:
        return [
            process
            for process in psutil.process_iter(["cwd"])
            if process.pid != os.getpid() and process.info["cwd"] == owned
        ]

    for sig in (signal.SIGTERM, signal.SIGKILL):
        processes = remaining()
        if not processes:
            return
        for process in processes:
            with suppress(psutil.NoSuchProcess):
                process.send_signal(sig)
        psutil.wait_procs(processes, timeout=2)
    if remaining():
        raise RuntimeError("Installed application processes survived shutdown")


async def command(*args: str, env: dict[str, str], deadline_seconds: int = 180) -> None:
    process = await start(*args, cwd=ROOT, env=env)
    try:
        code = await asyncio.wait_for(process.wait(), deadline_seconds)
        if code:
            raise RuntimeError(f"{args[0]} exited with status {code}")
    finally:
        await stop(process)


async def installed_smoke(executable: Path, env: dict[str, str], scratch: Path, port: int) -> None:
    """Verify one authenticated journey on the actual package, not the checkout bundle."""
    owner_token = "glm_owner_" + secrets.token_urlsafe(24)
    token_file = scratch / "installed-browser-token"
    token_file.write_text(owner_token, encoding="utf-8")
    token_file.chmod(0o600)
    env = {k: v for k, v in env.items() if k not in ("GLM_WEB_DIST", "GLM_AUTH_DISABLED")}
    env.update(
        GLM_OWNER_TOKEN=owner_token,
        GLM_HOST="127.0.0.1",
        GLM_PORT=str(port),
        GLM_SHUTDOWN_GRACE_SECONDS="5",
    )
    package_index = await start(
        str((await asyncio.to_thread(executable.resolve)).with_name("python")),
        "-c",
        "import glm; from pathlib import Path; "
        "print(Path(glm.__file__).resolve().parent / 'web_dist' / 'index.html')",
        env=env,
        cwd=scratch,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(package_index.communicate(), 10)
    finally:
        await stop(package_index)
    if package_index.returncode:
        raise RuntimeError("Could not locate the installed package's web bundle")
    index = await asyncio.to_thread(Path(stdout.decode().strip()).read_bytes)
    if not index:
        raise RuntimeError("The installed web index is empty")

    with (scratch / "installed-browser.log").open("w") as log:
        process = None
        try:
            process = await start(
                str(executable),
                "up",
                cwd=scratch,
                env=env,
                stdout=log,
                stderr=log,
            )
            async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                for _ in range(150):
                    if process.returncode is not None:
                        raise RuntimeError("Installed glm up exited before readiness")
                    try:
                        response = await client.get(env["GLM_E2E_BASE_URL"] + "/")
                        if response.status_code == 200:
                            if response.content != index:
                                raise RuntimeError("Served index differs from installed bundle")
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise TimeoutError("Installed application did not serve its index")
            test_env = {k: v for k, v in env.items() if k != "GLM_OWNER_TOKEN"}
            test_env["GLM_INSTALLED_SMOKE_TOKEN_FILE"] = str(token_file)
            await command(
                "pnpm",
                "--dir",
                "web",
                "exec",
                "playwright",
                "test",
                "tests/live/installed.spec.ts",
                "--config=playwright.live.config.ts",
                "--trace=off",
                env=test_env,
                deadline_seconds=150,
            )
        finally:
            try:
                if process is not None:
                    await stop(process)
            finally:
                await finish(asyncio.to_thread(reap_installed_children, scratch))
    print("Installed bundle and authenticated browser citation journey passed.", flush=True)


async def main() -> None:
    task = asyncio.current_task()
    assert task
    closing = False

    def cancel_once() -> None:
        if not closing and not task.cancelling():
            task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, cancel_once)
    scratch_root = ROOT / ".agent"
    scratch_root.mkdir(exist_ok=True)
    admin = {
        "dsn": os.environ["GLM_TEST_ADMIN_DSN"],
        "user": os.environ["GLM_TEST_ADMIN_USER"],
        "password": os.environ["GLM_TEST_ADMIN_PASSWORD"],
    }
    installed_path = os.environ.get("GLM_E2E_INSTALLED_GLM")
    installed = Path(installed_path) if installed_path else None
    if installed:
        if not installed.is_absolute() or not os.access(installed, os.X_OK):
            raise ValueError("GLM_E2E_INSTALLED_GLM must name an absolute installed executable")
    else:
        # Building is also local: warm dependency caches before running this suite.
        await command("make", "web", env=dict(os.environ), deadline_seconds=180)
    name = "GLMT_" + secrets.token_hex(12).upper()
    name_uninit = "GLMT_U_" + secrets.token_hex(8).upper()
    name_outdated = "GLMT_M_" + secrets.token_hex(8).upper()
    name_interrupted = "GLMT_R_" + secrets.token_hex(8).upper()
    key = "GLM_WEB_LIVE_PASSWORD_" + secrets.token_hex(6).upper()
    os.environ[key] = secrets.token_urlsafe(32)
    cfg = DatabaseConfig(dsn=admin["dsn"], user=name, password_env=key)
    cfg_uninit = DatabaseConfig(dsn=admin["dsn"], user=name_uninit, password_env=key)
    cfg_outdated = DatabaseConfig(dsn=admin["dsn"], user=name_outdated, password_env=key)
    cfg_interrupted = DatabaseConfig(dsn=admin["dsn"], user=name_interrupted, password_env=key)
    processes: list[asyncio.subprocess.Process] = []
    logs = []
    registry = None
    created_users: list[str] = []
    with (
        tempfile.TemporaryDirectory(dir=scratch_root, prefix="web-live-") as directory,
        isolated_process(Path(directory) / "config"),
    ):
        scratch = Path(directory)
        path = scratch / "databases.toml"
        path.write_text(f'[databases.live]\ndsn="{cfg.dsn}"\nuser="{name}"\npassword_env="{key}"\n')
        models = scratch / "models.toml"
        models.write_text(
            '[defaults]\nchat="fake-chat"\nfast="fake-fast"\n'
            '[profiles.fake-chat]\nprovider="fake"\nmodel="fixture-v1"\n'
            'label="Research fixture"\ndelay=0.06\n'
            '[profiles.fake-alt]\nprovider="fake"\nmodel="fixture-v2"\n'
            'label="Alternate fixture"\ndelay=0.04\n'
            '[profiles.fake-fast]\nprovider="fake"\nmodel="fixture-fast"\n'
            'label="Fast fixture"\n'
        )
        (scratch / "field.md").write_text(
            "# Shade observations\n\nShade connects walking routes to transit stops. "
            "Field measurements in Taiwan support a continuous canopy.\n\n"
            "## Comparison\n\n| Route | Shade |\n|---|---|\n| Station | Continuous |\n\n"
            "```text\nshade = trees + shelter\n```\n\n- Observe shade at noon.\n"
            "- Check walking routes in each season.\n"
        )
        pdf = Canvas(str(scratch / "shade.pdf"))
        pdf.drawString(72, 740, "Shade study: transit shelters reduce heat while people wait.")
        pdf.drawString(
            72, 710, "Shade should connect pedestrian crossings and nearby transit stops."
        )
        pdf.save()
        (scratch / "unsupported.bin").write_bytes(bytes(range(256)) * 8)
        port = reserve_port()
        oci_config = scratch / "oci.config"
        oci_config.write_text("")
        env = {
            **os.environ,
            "GLM_DATABASES_FILE": str(path),
            "GLM_OCI_CONFIG_FILE": str(oci_config),
            "GLM_CLOUD_CONFIG_DIR": str(scratch / "cloud"),
            "GLM_MODELS_FILE": str(models),
            "GLM_AUTH_DISABLED": "1",
            "GLM_ALLOW_PRIVATE_URLS": "1",
            "GLM_SESSION_SECURE": "0",
            "GLM_WEB_DIST": str(ROOT / "server/src/glm/web_dist"),
            "GLM_SPOOL_DIR": str(scratch / "spool"),
            "GLM_WORKER_POLL_SECONDS": "0.5",
            "GLM_WORKER_IDLE_SECONDS": "0.5",
            "GLM_E2E_BASE_URL": f"http://127.0.0.1:{port}",
            "GLM_E2E_NOTEBOOK": "live",
            "GLM_LIVE_FIXTURES": str(scratch),
            "GLM_E2E_LIVE_OUTPUT_DIR": str(scratch / "playwright-live"),
            "GLM_SHOTS_DIR": os.environ.get("GLM_SHOTS_DIR", str(scratch_root / "live-shots")),
        }
        try:
            created_users.append(name)
            await bootstrap(cfg, admin["user"], admin["password"])
            registry = DatabaseRegistry(Settings(databases_file=path, auth_disabled=True))
            await initialize(registry, "live", "Research notebook · 研究筆記本", "fake")
            if installed:
                await installed_smoke(installed, env, scratch, port)
                return
            glm = str(Path(sys.executable).parent / "glm")
            for label, args in (
                ("api", ("serve", "--host", "127.0.0.1", "--port", str(port))),
                ("worker", ("worker",)),
            ):
                log = (scratch_root / f"e2e-live-{label}.log").open("w")
                logs.append(log)
                processes.append(
                    await start(
                        glm,
                        *args,
                        cwd=ROOT,
                        env=env,
                        stdout=log,
                        stderr=log,
                    )
                )
            async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
                for _ in range(150):
                    if any(p.returncode is not None for p in processes):
                        raise RuntimeError(
                            "API or worker exited before readiness; see .agent/e2e-live-*.log"
                        )
                    try:
                        if (
                            await client.get(env["GLM_E2E_BASE_URL"] + "/api/v1/health")
                        ).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise TimeoutError("API did not start")
            failures = []
            for args in (
                ("pnpm", "--dir", "web", "test", "tests/contracts.test.ts"),
                (
                    "pnpm",
                    "--dir",
                    "web",
                    "exec",
                    "playwright",
                    "test",
                    "tests/live/workspace.spec.ts",
                    "tests/live/learn.spec.ts",
                    "tests/live/startup.spec.ts",
                    "--config=playwright.live.config.ts",
                ),
            ):
                try:
                    await command(*args, env=env, deadline_seconds=420)
                except RuntimeError as exc:
                    preserve_failure(scratch, "workspace")
                    failures.append(str(exc))

            # Second pass: real server with authentication enabled (owner, rw token, ro token)
            await stop(processes.pop(0))
            created_users.extend([name_uninit, name_outdated, name_interrupted])
            path.write_text(
                f'[databases.live]\ndsn="{cfg.dsn}"\nuser="{name}"\npassword_env="{key}"\n'
                f'[databases.uninit]\ndsn="{cfg_uninit.dsn}"\nuser="{name_uninit}"\npassword_env="{key}"\n'
                f'[databases.outdated]\ndsn="{cfg_outdated.dsn}"\nuser="{name_outdated}"\npassword_env="{key}"\n'
                f'[databases.interrupted]\ndsn="{cfg_interrupted.dsn}"\nuser="{name_interrupted}"\npassword_env="{key}"\n'
            )
            await bootstrap(cfg_uninit, admin["user"], admin["password"])
            await bootstrap(cfg_outdated, admin["user"], admin["password"])
            await bootstrap(cfg_interrupted, admin["user"], admin["password"])
            await registry.close()
            registry = DatabaseRegistry(Settings(databases_file=path, auth_disabled=True))
            await initialize(registry, "outdated", "Outdated notebook", "fake")
            async with registry.connection("outdated") as conn:
                await execute(
                    conn,
                    "delete from schema_migrations where version = "
                    "(select max(version) from schema_migrations)",
                )
                await conn.commit()
            registry.invalidate("outdated")
            await initialize(registry, "interrupted", "Interrupted notebook", "fake")
            from glm.store import archive as archive_store

            async with registry.connection("interrupted") as conn:
                await archive_store.set_mark(
                    conn,
                    restore_id="01J00000000000000000000000",
                    state="failed",
                    phase="migrating",
                    actor="user:owner",
                    archive={},
                    target={"dropped": True},
                )
                from glm.db import migrations

                latest = migrations.discover()[-1]
                await archive_store.journal_set_checksum(conn, latest.version, latest.checksum)
                await conn.commit()
            registry.invalidate("interrupted")
            owner_token = "glm_owner_" + secrets.token_urlsafe(24)
            auth_env = {k: v for k, v in env.items() if k != "GLM_AUTH_DISABLED"}
            auth_env["GLM_OWNER_TOKEN"] = owner_token
            auth_env["GLM_SESSION_SECURE"] = "0"
            auth_env["GLM_ARCHIVE_SETTLE_SECONDS"] = "0"
            auth_log = (scratch_root / "e2e-live-api-auth.log").open("w")
            logs.append(auth_log)
            auth_api = await start(
                glm,
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                cwd=ROOT,
                env=auth_env,
                stdout=auth_log,
                stderr=auth_log,
            )
            processes.append(auth_api)
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                for _ in range(150):
                    if auth_api.returncode is not None:
                        raise RuntimeError(
                            "Authenticated API exited before readiness; "
                            "see .agent/e2e-live-api-auth.log"
                        )
                    try:
                        if (
                            await client.get(auth_env["GLM_E2E_BASE_URL"] + "/api/v1/health")
                        ).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise TimeoutError("Authenticated API did not start")

                headers = {"Authorization": f"Bearer {owner_token}"}
                rw_res = await client.post(
                    f"{auth_env['GLM_E2E_BASE_URL']}/api/v1/notebooks/live/tokens",
                    headers=headers,
                    json={"name": "live-rw", "scopes": ["read", "write"]},
                )
                rw_res.raise_for_status()
                ro_res = await client.post(
                    f"{auth_env['GLM_E2E_BASE_URL']}/api/v1/notebooks/live/tokens",
                    headers=headers,
                    json={"name": "live-ro", "scopes": ["read"]},
                )
                ro_res.raise_for_status()
                tokens_file = scratch / "tokens.json"
                tokens_file.write_text(
                    json.dumps(
                        {
                            "owner": owner_token,
                            "rw": rw_res.json()["token"],
                            "ro": ro_res.json()["token"],
                        }
                    )
                )
                tokens_file.chmod(0o600)

            test_auth_env = {k: v for k, v in auth_env.items() if k != "GLM_OWNER_TOKEN"}
            test_auth_env["GLM_LIVE_TOKENS_FILE"] = str(tokens_file)
            try:
                await command(
                    "pnpm",
                    "--dir",
                    "web",
                    "exec",
                    "playwright",
                    "test",
                    "tests/live/auth.spec.ts",
                    "--config=playwright.live.config.ts",
                    env=test_auth_env,
                    # Recovery alone allows two schema rebuilds (540 s); leave a minute
                    # each for the other four auth flows and browser teardown.
                    deadline_seconds=840,
                )
            except RuntimeError as exc:
                preserve_failure(scratch, "auth")
                failures.append(str(exc))

            if failures:
                raise RuntimeError("Live verification failed: " + "; ".join(failures))
            print(
                "Live browser flows and the shared API contract passed against real Oracle.",
                flush=True,
            )
        finally:
            closing = True
            for process in reversed(processes):
                await stop(process)
            for log in logs:
                log.close()
            if registry:
                await registry.close()
            if created_users:
                async with oracledb.connect_async(**admin) as conn:
                    for schema_user in created_users:
                        for attempt in range(100):
                            try:
                                await execute(conn, f"drop user {identifier(schema_user)} cascade")
                                break
                            except Exception as exc:
                                if error_code(exc) == 1918:
                                    break
                                if error_code(exc) != 1940 or attempt == 99:
                                    raise
                                await asyncio.sleep(0.1)
            os.environ.pop(key, None)
            print("Stopped owned processes and dropped the disposable notebook schema.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
