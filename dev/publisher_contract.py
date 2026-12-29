"""Local API/worker harness; the shell's EXIT trap also retries schema cleanup."""

import asyncio
import json
import os
import secrets
import signal
import socket
import sys
from pathlib import Path
from typing import TextIO

import httpx
import oracledb

from glm.config import Settings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.db.sql import error_code, execute, identifier, rows

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = "contract"
CLI = ("uv", "--directory", str(ROOT / "server"), "run", "glm")


def admin_args() -> dict[str, str]:
    dsn = os.environ["GLM_TEST_ADMIN_DSN"]
    params = oracledb.ConnectParams()
    params.parse_connect_string(dsn)
    if params.host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Publisher contract requires a loopback dev Oracle DSN")
    return {
        "dsn": dsn,
        "user": os.environ["GLM_TEST_ADMIN_USER"],
        "password": os.environ["GLM_TEST_ADMIN_PASSWORD"],
    }


def reserve_port() -> int:
    start = int(os.environ.get("GLM_PORT", "0"))
    for port in range(start, start + (10 if start else 1)):
        with socket.socket() as reservation:
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                reservation.bind(("127.0.0.1", port))
            except OSError:
                continue
            return reservation.getsockname()[1]
    raise RuntimeError("No free port in the reserved lane range")


async def stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()


async def cleanup(scratch: Path) -> None:
    marker = scratch / "schema.json"
    if not marker.exists():
        return
    schema = json.loads(marker.read_text())["schema"]
    if not schema.startswith("GLMT_"):
        raise ValueError("Refusing cleanup of a non-test schema")
    async with oracledb.connect_async(**admin_args()) as conn:
        conn.call_timeout = 30000
        try:
            await execute(conn, f"drop user {identifier(schema)} cascade")
        except Exception as exc:
            if error_code(exc) != 1918:
                raise
    marker.unlink()
    print(f"Cleanup: dropped {schema}", flush=True)


async def run(scratch: Path, checkout: Path) -> int:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    admin = admin_args()
    schema = "GLMT_P_" + secrets.token_hex(10).upper()
    password_key = "GLM_CONTRACT_DB_PASSWORD"
    os.environ[password_key] = secrets.token_urlsafe(32)
    # Overwrite optional production settings, including secrets inherited by the shell.
    for key in (
        "GLM_BACKUP_DIR",
        "GLM_ARCHIVE_PASSPHRASE_FILE",
        "GLM_BUILD_INFO_FILE",
        "GLM_MCP_FILE_ROOT",
        "GLM_ONNX_MODEL_PATH",
    ):
        os.environ.pop(key, None)
    os.environ.update(
        {
            "GLM_AUTH_DISABLED": "0",
            "GLM_OWNER_TOKEN": secrets.token_urlsafe(32),
            "GLM_WORKER_POLL_SECONDS": "0.2",
            "GLM_WORKER_IDLE_SECONDS": "0.2",
        }
    )
    cfg = DatabaseConfig(dsn=admin["dsn"], user=schema, password_env=password_key)
    config = Path(os.environ["GLM_CONFIG_DIR"])
    path = config / "databases.toml"
    path.write_text(
        f"[databases.{NOTEBOOK}]\ndsn={json.dumps(cfg.dsn)}\n"
        f'user="{schema}"\npassword_env="{password_key}"\n'
    )
    (config / "models.toml").write_text(
        '[defaults]\nchat="fake"\nfast="fake"\n'
        '[profiles.fake]\nprovider="fake"\nmodel="fixture-v1"\n'
    )
    (config / "channels.toml").write_text("")
    (config / "oci.config").write_text("")
    (scratch / "schema.json").write_text(json.dumps({"schema": schema}))
    processes: list[asyncio.subprocess.Process] = []
    logs: list[TextIO] = []
    registry = DatabaseRegistry(Settings())
    token = ""
    try:
        print(f"1. Creating disposable schema {schema}", flush=True)
        await bootstrap(cfg, admin["user"], admin["password"])
        await initialize(registry, NOTEBOOK, "Publisher contract", "fake")
        print("2. Migrations applied; deterministic fake embedder selected", flush=True)
        cli = await asyncio.create_subprocess_exec(
            "timeout",
            "60",
            *CLI,
            "token",
            "create",
            NOTEBOOK,
            "--name",
            "contract",
            "--scope",
            "ingest",
            "--producer",
            "curator",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        processes.append(cli)
        output, _ = await cli.communicate()
        if cli.returncode:
            raise RuntimeError("Repo CLI token creation failed")
        token = json.loads(output)["token"]
        if not token.startswith("glmi_"):
            raise RuntimeError("CLI did not mint an ingest credential")
        token_dir = scratch / "credentials"
        token_dir.mkdir(mode=0o700)
        token_file = token_dir / "publisher.token"
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (token + "\n").encode())
        finally:
            os.close(fd)
        attest = await asyncio.create_subprocess_exec(
            "timeout",
            "60",
            *CLI,
            "producer",
            "attest",
            NOTEBOOK,
            "curator",
            "--allow",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        processes.append(attest)
        if await attest.wait():
            raise RuntimeError("Repo CLI producer attestation grant failed")
        print(
            "3. CLI created producer with attestation and stored credential privately", flush=True
        )
        port = reserve_port()
        base = f"http://127.0.0.1:{port}"
        servers = []
        for label, args in (
            ("api", ("serve", "--host", "127.0.0.1", "--port", str(port))),
            ("worker", ("worker",)),
        ):
            log = (scratch / f"{label}.log").open("w")
            logs.append(log)
            process = await asyncio.create_subprocess_exec(
                "timeout",
                "600",
                *CLI,
                *args,
                cwd=ROOT,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
            processes.append(process)
            servers.append(process)
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            for _ in range(150):
                if any(p.returncode is not None for p in servers):
                    raise RuntimeError("API/worker exited during startup")
                try:
                    if (await client.get(base + "/api/v1/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise TimeoutError("API did not become healthy")
        print(f"4. API healthy at {base}; worker started; running client make contract", flush=True)
        env = {
            **os.environ,
            "BRAIN_TEST_GLM_URL": base,
            "BRAIN_TEST_GLM_NOTEBOOK": NOTEBOOK,
            "BRAIN_TEST_GLM_TOKEN_FILE": str(token_file),
            "PATH": os.environ["GLM_CONTRACT_GO_DIR"] + os.pathsep + os.environ["PATH"],
        }
        client_test = await asyncio.create_subprocess_exec(
            "timeout",
            "300",
            "make",
            "-C",
            str(checkout),
            "contract",
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
            umask=0o022,
        )
        processes.append(client_test)
        output, _ = await client_test.communicate()
        print(output.decode(errors="replace").replace(token, "[REDACTED]"), end="", flush=True)
        code = client_test.returncode
        assert code is not None
        print(f"5. Client contract exit status: {code}", flush=True)
        async with registry.connection(NOTEBOOK) as conn:
            states = await rows(
                conn,
                "select state,failure_code,count(*) n from publish_receipts "
                "group by state,failure_code order by state,failure_code",
            )
            print("Receipt outcomes: " + json.dumps(states), flush=True)
        return code
    finally:
        for process in reversed(processes):
            await stop(process)
        for log in logs:
            log.close()
        await registry.close()
        print("Cleanup: API, worker and client processes stopped", flush=True)
        # Diagnostics exclude the token even if a child unexpectedly echoed it.
        for label in ("api", "worker"):
            log_path = scratch / f"{label}.log"
            if log_path.exists():
                tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-15:])
                if token:
                    tail = tail.replace(token, "[REDACTED]")
                print(f"{label} log tail:\n{tail}", flush=True)
        await cleanup(scratch)


if __name__ == "__main__":
    if sys.argv[1] == "cleanup":
        asyncio.run(cleanup(Path(sys.argv[2])))
    else:
        raise SystemExit(asyncio.run(run(Path(sys.argv[2]), Path(sys.argv[3]))))
