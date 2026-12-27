"""Real cookie-authenticated browser downloads and recovery after killing a loading server."""
# ruff: noqa: F811

import asyncio
import os
import socket
import sys
from pathlib import Path

import httpx
import pytest
from archive_support import add_notebook, fill_lived_in, remove_notebook, target  # noqa: F401
from conftest import Sandbox

from glm.archive.restore import verify_file
from glm.db.lifecycle import initialize

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = """
import asyncio, os, sys
from pathlib import Path
import uvicorn
from glm.store.archive import TableLoader
if os.getenv('ARCHIVE_TEST_PAUSE'):
    original = TableLoader.flush
    async def flush(self, *args, **kwargs):
        pending = self.pending_rows
        await original(self, *args, **kwargs)
        if pending:
            Path(os.environ['ARCHIVE_TEST_PAUSE']).write_text('loading')
            await asyncio.sleep(300)
    TableLoader.flush = flush
uvicorn.run('glm.api.app:create_app', factory=True, host='127.0.0.1', port=int(sys.argv[1]),
    log_level='warning')
"""


@pytest.mark.live
async def test_authenticated_browser_download_restore_and_killed_recovery(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (ROOT / "web/dist/index.html").exists(), "Build web first"
    await fill_lived_in(db, tmp_path)
    _, name = await add_notebook(db, "killed", monkeypatch)
    await initialize(db.registry, "killed", "Kill recovery", "fake")
    launcher = tmp_path / "server.py"
    launcher.write_text(LAUNCHER)
    signal = tmp_path / "loading"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "GLM_DATABASES_FILE": str(db.path),
        "GLM_AUTH_DISABLED": "0",
        "GLM_OWNER_TOKEN": "archive-browser-owner",
        "GLM_SESSION_SECURE": "0",
        "GLM_WEB_DIST": str(ROOT / "web/dist"),
        "GLM_ARCHIVE_SETTLE_SECONDS": "0",
        "GLM_ARCHIVE_RUNNING_SECONDS": "60",  # Use the production lease/call budget.
        "GLM_ARCHIVE_KDF_MEMORY_KIB": "8192",
        "GLM_ARCHIVE_BASE": base,
        "GLM_ARCHIVE_BROWSER_DIR": str(tmp_path),
        "GLM_MODELS_FILE": str(tmp_path / "models.toml"),
    }
    server = None

    async def start(pause: bool) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(launcher),
            str(port),
            env={**env, **({"ARCHIVE_TEST_PAUSE": str(signal)} if pause else {})},
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            async with httpx.AsyncClient() as client, asyncio.timeout(30):
                while True:
                    assert proc.returncode is None
                    try:
                        if (await client.get(base + "/")).status_code == 200:
                            return proc
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.1)
        except BaseException:
            proc.kill()
            await proc.wait()
            raise

    async def browse(mode: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "node",
            "tests/archive-live.mjs",
            cwd=ROOT / "web",
            env={**env, "GLM_ARCHIVE_BROWSER_MODE": mode},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), 150)
            assert proc.returncode == 0, output.decode()
            print(output.decode(), flush=True)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    try:
        server = await start(False)
        await browse("download")
        assert not verify_file(tmp_path / "plain.glma")["encrypted"]
        assert verify_file(tmp_path / "encrypted.glma", "臺灣研究封存密碼2026")["encrypted"]
        await browse("restore")
        server.terminate()
        await asyncio.wait_for(server.wait(), 20)
        server = await start(True)
        await browse("start")
        async with asyncio.timeout(30):
            while not signal.exists():  # noqa: ASYNC110 - cross-process file signal
                await asyncio.sleep(0.1)
        server.kill()
        await server.wait()
        server = await start(False)
        # Wait on actual lease state, not a fixed guessed recovery delay.
        async with (
            httpx.AsyncClient(headers={"Authorization": "Bearer archive-browser-owner"}) as client,
            asyncio.timeout(120),
        ):
            while True:
                response = await client.get(base + "/api/v1/notebooks/killed/archive/restore")
                if response.json()["restore"]["state"] == "incomplete":
                    break
                await asyncio.sleep(0.1)
        await browse("recover")
    finally:
        if server and server.returncode is None:
            server.terminate()
            try:
                await asyncio.wait_for(server.wait(), 20)
            except TimeoutError:
                server.kill()
                await server.wait()
        await remove_notebook(db, "killed", name)
