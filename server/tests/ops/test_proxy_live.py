import asyncio
import json
import os
import secrets
import socket
import subprocess
import tarfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import Sandbox
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from port_support import ephemeral_ports
from pydantic import SecretStr

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db import models
from glm.db.sql import transaction
from glm.dto import SourceCreate, TokenCreate
from glm.ingest import service as ingest_service
from glm.jobs.worker import Worker
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import audit, tokens

PASSAGE = (
    "Tree canopies cool urban sidewalks by 4 degrees Celsius during summer afternoons. "
    "Dense street shade also reduces asphalt surface temperatures by 12 degrees Celsius. "
    "Pedestrian thermal comfort improves along shaded transit corridors."
)


def _allocate_ports(count: int, base: int | None = None, span: int = 10) -> list[int]:
    if os.getenv("PYTEST_XDIST_WORKER"):
        return ephemeral_ports(count)
    start = base if base is not None else int(os.environ.get("GLM_PORT", "18520"))
    found: list[int] = []
    for port in range(start, start + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                found.append(port)
                if len(found) == count:
                    return found
            except OSError:
                continue
    raise RuntimeError(f"Could not allocate {count} ports in {start}..{start + span - 1}")


def _write_models_toml(tmp_path: Path) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.fast]\nprovider = "fake"\ndelay = 0.0\n\n'
        '[profiles.stream_check]\nprovider = "fake"\ndelay = 0.03\n\n'
        '[profiles.slow100]\nprovider = "fake"\ndelay = 1.55\n\n'
        '[defaults]\nchat = "stream_check"\nfast = "fast"\n'
    )
    path.chmod(0o600)
    return path


def _ensure_tls_cert(tmp_path: Path) -> None:
    cert_file = tmp_path / "nginx.crt"
    key_file = tmp_path / "nginx.key"
    if cert_file.exists() and key_file.exists():
        return
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )


def _prepare_nginx_runtime(tmp_path: Path, app_port: int, http_port: int, https_port: int) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    source_conf = (repo_root / "deploy/proxy/nginx.conf").read_text()
    _ensure_tls_cert(tmp_path)

    adapted = (
        source_conf.replace("server 127.0.0.1:8000;", f"server 127.0.0.1:{app_port};")
        .replace("listen 80;", f"listen 127.0.0.1:{http_port};")
        .replace("listen [::]:80;", "")
        .replace("listen 443 ssl;", f"listen 127.0.0.1:{https_port} ssl;")
        .replace("listen [::]:443 ssl;", "")
        .replace("/etc/ssl/certs/google-lm.crt", "/etc/nginx/certs/nginx.crt")
        .replace("/etc/ssl/private/google-lm.key", "/etc/nginx/certs/nginx.key")
    )
    main_conf = tmp_path / "nginx-main.conf"
    main_conf.write_text(
        "worker_processes 1;\n"
        "pid /tmp/nginx.pid;\n"
        "error_log /dev/stderr notice;\n"
        "events { worker_connections 128; }\n"
        "http {\n"
        "    include /etc/nginx/mime.types;\n"
        "    default_type application/octet-stream;\n"
        "    access_log off;\n"
        "    client_body_temp_path /tmp/client_temp;\n"
        "    proxy_temp_path /tmp/proxy_temp;\n"
        "    fastcgi_temp_path /tmp/fastcgi_temp;\n"
        "    uwsgi_temp_path /tmp/uwsgi_temp;\n"
        "    scgi_temp_path /tmp/scgi_temp;\n"
        f"{adapted}\n"
        "}\n"
    )
    return main_conf


def _start_proxy_container(
    name: str, tmp_path: Path, app_port: int, proxy_port: int, http_port: int, https_port: int
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        (repo_root / "deploy/proxy/Caddyfile")
        .read_text()
        .replace(
            "\tadmin ", "\tdefault_bind 127.0.0.1\n\tauto_https disable_redirects\n\tadmin ", 1
        )
    )
    _ensure_tls_cert(tmp_path)
    main_conf = _prepare_nginx_runtime(tmp_path, app_port, http_port, https_port)
    # Read the static Caddy executable from the cached image, without another container/pull.
    saved = tmp_path / "caddy-image.tar"
    subprocess.run(
        ["docker", "image", "save", "-o", str(saved), "caddy:2.11.9-alpine"],
        check=True,
        capture_output=True,
        timeout=60,
    )
    caddy_binary = tmp_path / "caddy"
    try:
        with tarfile.open(saved) as archive:
            manifest = archive.extractfile("manifest.json")
            assert manifest is not None
            for layer_name in json.load(manifest)[0]["Layers"]:
                layer_file = archive.extractfile(layer_name)
                assert layer_file is not None
                with tarfile.open(fileobj=layer_file) as layer:
                    for member in layer:
                        if member.name.lstrip("./") == "usr/bin/caddy" and member.isfile():
                            binary = layer.extractfile(member)
                            assert binary is not None
                            caddy_binary.write_bytes(binary.read())
        assert caddy_binary.exists(), "Cached Caddy image has no static executable"
        caddy_binary.chmod(0o755)
    finally:
        saved.unlink(missing_ok=True)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--network",
            "host",
            "-e",
            f"GLM_SITE_ADDRESS=https://127.0.0.1:{proxy_port}",
            "-e",
            "GLM_CADDY_TLS=tls /etc/caddy/certs/nginx.crt /etc/caddy/certs/nginx.key",
            "-e",
            f"GLM_UPSTREAM=127.0.0.1:{app_port}",
            "-e",
            "GLM_CADDY_ADMIN=off",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{tmp_path}:/etc/caddy/certs:ro",
            "-v",
            f"{main_conf}:/etc/nginx/nginx.conf:ro",
            "-v",
            f"{tmp_path}:/etc/nginx/certs:ro",
            "--entrypoint",
            "/bin/sh",
            "nginx:1.29-alpine",
            "-c",
            "/etc/caddy/certs/caddy run --config /etc/caddy/Caddyfile --adapter caddyfile & "
            "exec nginx -g 'daemon off;'",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )


def _remove_container(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)


async def _wait_http_ok(url: str, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    async with httpx.AsyncClient(verify=False, timeout=2.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"{url}/api/v1/health")
                if resp.status_code == 200 and resp.json().get("status") == "ok":
                    return
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.1)  # noqa: ASYNC110
    raise RuntimeError(f"Proxy at {url} did not become ready")


async def _measure_sse_stream(
    client: httpx.AsyncClient, thread_id: str, model_name: str
) -> dict[str, float | int]:
    t0 = time.perf_counter()
    first_event_ms: float | None = None
    first_delta_ms: float | None = None
    delta_count = 0
    completed = False

    async with client.stream(
        "POST",
        f"/api/v1/notebooks/test/threads/{thread_id}/messages",
        json={
            "content": "How much do tree canopies cool sidewalks?",
            "model": model_name,
            "stream": True,
        },
        timeout=180.0,
    ) as resp:
        assert resp.status_code == 200, (await resp.aread()).decode()
        if "nginx" not in resp.headers.get("server", "").lower():
            assert resp.headers.get("x-accel-buffering") == "no"
        assert "no-cache" in resp.headers.get("cache-control", "")
        current_event = ""
        async for line in resp.aiter_lines():
            now_ms = (time.perf_counter() - t0) * 1000
            if line.startswith("event: "):
                current_event = line[7:].strip()
                if first_event_ms is None:
                    first_event_ms = now_ms
                if current_event == "delta":
                    delta_count += 1
                    if first_delta_ms is None:
                        first_delta_ms = now_ms
                elif current_event == "message.completed":
                    completed = True

    total_ms = (time.perf_counter() - t0) * 1000
    assert completed, "SSE stream did not emit message.completed"
    assert first_event_ms is not None
    assert first_delta_ms is not None
    assert delta_count >= 5
    return {
        "first_event_ms": round(first_event_ms, 1),
        "first_delta_ms": round(first_delta_ms, 1),
        "total_ms": round(total_ms, 1),
        "deltas": delta_count,
    }


async def _exercise_webdav_30mb(
    base_url: str, username: str, password: str, forwarded_for: str
) -> dict[str, float | int]:
    auth = httpx.BasicAuth(username, password)
    headers = {"X-Forwarded-For": forwarded_for}
    resource_id = "a1b2c3d4e5f60123456789abcdef0123"
    payload = b"X" * (30 * 1024 * 1024)

    async with httpx.AsyncClient(
        base_url=base_url,
        auth=auth,
        headers=headers,
        verify=False,
        timeout=120.0,
        trust_env=False,
    ) as dav:
        prop = await dav.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
        assert prop.status_code == 207
        assert b"info.json" in prop.content

        mkcol = await dav.request("MKCOL", "/dav/test/.resource")
        assert mkcol.status_code in {405, 201}

        t0 = time.perf_counter()
        put_resp = await dav.put(f"/dav/test/.resource/{resource_id}", content=payload)
        put_ms = (time.perf_counter() - t0) * 1000
        assert put_resp.status_code in {201, 204}, put_resp.text

        t1 = time.perf_counter()
        get_resp = await dav.get(f"/dav/test/.resource/{resource_id}")
        get_ms = (time.perf_counter() - t1) * 1000
        assert get_resp.status_code == 200
        assert len(get_resp.content) == len(payload)

        del_resp = await dav.delete(f"/dav/test/.resource/{resource_id}")
        assert del_resp.status_code == 204

    return {
        "bytes": len(payload),
        "put_ms": round(put_ms, 1),
        "get_ms": round(get_ms, 1),
    }


async def _exercise_mcp(base_url: str, token: str) -> list[str]:
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        verify=False,
        timeout=30.0,
        trust_env=False,
    ) as http:
        async with streamable_http_client(f"{base_url}/mcp/test", http_client=http) as (
            read,
            write,
            _,
        ):
            async with ClientSession(
                read,
                write,
                client_info=types.Implementation(name="proxy-live-test", version="1.0"),
            ) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                names = [t.name for t in tools_res.tools]
                assert "search" in names
                call_res = await session.call_tool("search", {"query": "canopies cool sidewalks"})
                assert not call_res.isError
                return names


async def _verify_disconnect_propagates(client: httpx.AsyncClient, thread_id: str) -> float:
    t0 = time.perf_counter()
    async with client.stream(
        "POST",
        f"/api/v1/notebooks/test/threads/{thread_id}/messages",
        json={
            "content": "How much do tree canopies cool sidewalks?",
            "model": "slow100",
            "stream": True,
        },
        timeout=30.0,
    ) as resp:
        assert resp.status_code == 200
        async for line in resp.aiter_lines():
            if line.startswith("event: delta"):
                break
    # Client closed stream mid-answer; wait briefly for proxy -> upstream disconnect propagation
    # and verify the thread is no longer locked (can start a new message immediately).
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        follow = await client.post(
            f"/api/v1/notebooks/test/threads/{thread_id}/messages",
            json={"content": "Follow up after disconnect", "model": "fast", "stream": False},
        )
        if follow.status_code == 200:
            return round((time.perf_counter() - t0) * 1000, 1)
        await asyncio.sleep(0.1)  # noqa: ASYNC110
    raise AssertionError("Thread remained busy after client disconnect through proxy")


async def _exercise_browser_cookie_session_and_write(
    base_url: str, owner_token: str, label: str
) -> None:
    browser_headers = {
        "Origin": base_url,
        "X-GLM-Request": "1",
    }
    async with httpx.AsyncClient(
        base_url=base_url,
        headers=browser_headers,
        verify=False,
        timeout=30.0,
        trust_env=False,
    ) as browser:
        login = await browser.post("/api/v1/session", json={"token": owner_token})
        assert login.status_code == 200, login.text
        assert login.json()["authenticated"] is True
        assert "glm_session" in browser.cookies

        # Perform a cookie-authenticated write (no Authorization header) through the TLS proxy.
        write_resp = await browser.post(
            "/api/v1/notebooks/test/tokens",
            json={"name": f"cookie-write-{label}", "scopes": ["read"]},
        )
        assert write_resp.status_code == 201, write_resp.text


@asynccontextmanager
async def _running_upstream(
    db: Sandbox, tmp_path: Path, app_port: int, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[str, str, dict[str, str]]]:
    models_path = _write_models_toml(tmp_path)
    monkeypatch.setenv("GLM_MODELS_FILE", str(models_path))
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1,::1")
    db.registry.settings.owner_token = SecretStr("proxy-live-owner")

    async with db.connection() as conn, transaction(conn):
        conn.call_timeout = 60_000
        await models.load(conn, Path(os.environ["GLM_ONNX_MODEL_PATH"]))
        reader = await tokens.create(conn, TokenCreate(name="mcp-reader", scopes=["read"]))
        await ingest_service.create(
            conn,
            SourceCreate(
                kind="note",
                title="Urban Canopy Study",
                media_type="text/markdown",
                created_by="owner",
            ),
            f"# Urban Canopy Study\n\n{PASSAGE}\n".encode(),
        )
    worker = Worker(db.registry)
    while await worker.tick():
        pass
    await worker.drain()

    app = create_app(registry=db.registry)
    profiles = Profiles(ModelSettings(models_file=models_path))
    app.state.answers = Answers(db.registry, profiles)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", app_port))
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", lifespan="on", proxy_headers=False)
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await _wait_http_ok(f"http://127.0.0.1:{app_port}")
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{app_port}",
            headers={"Authorization": "Bearer proxy-live-owner"},
            trust_env=False,
        ) as client:
            enabled = await client.post("/api/v1/notebooks/test/joplin/enable")
            assert enabled.status_code == 200
            joplin_creds = enabled.json()
        yield f"http://127.0.0.1:{app_port}", reader.token, joplin_creds
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        sock.close()


@pytest.mark.live
@pytest.mark.onnx
async def test_live_caddy_and_nginx_reverse_proxies(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_port, caddy_port, nginx_http_port, nginx_https_port = _allocate_ports(4)
    suffix = secrets.token_hex(4)
    proxy_name = f"glm-w3-deploy-proxies-{suffix}"

    async with _running_upstream(db, tmp_path, app_port, monkeypatch) as (
        direct_url,
        mcp_token,
        joplin_creds,
    ):
        auth_headers = {"Authorization": "Bearer proxy-live-owner"}

        # 1. Baseline direct (no-proxy) SSE measurement.
        async with httpx.AsyncClient(
            base_url=direct_url, headers=auth_headers, timeout=60.0, trust_env=False
        ) as direct_client:
            t_resp = await direct_client.post("/api/v1/notebooks/test/threads", json={})
            assert t_resp.status_code == 201
            direct_stats = await _measure_sse_stream(
                direct_client, t_resp.json()["id"], "stream_check"
            )
            assert direct_stats["first_delta_ms"] < direct_stats["total_ms"] * 0.4

        # 2. Caddy TLS container verification.
        try:
            _start_proxy_container(
                proxy_name, tmp_path, app_port, caddy_port, nginx_http_port, nginx_https_port
            )
            caddy_url = f"https://127.0.0.1:{caddy_port}"
            await _wait_http_ok(caddy_url)
            await _exercise_browser_cookie_session_and_write(caddy_url, "proxy-live-owner", "caddy")
            async with httpx.AsyncClient(
                base_url=caddy_url,
                headers={**auth_headers, "X-Forwarded-For": "203.0.113.88"},
                verify=False,
                timeout=180.0,
                trust_env=False,
                transport=httpx.AsyncHTTPTransport(local_address="127.0.0.2", verify=False),
            ) as caddy_client:
                t_resp = await caddy_client.post("/api/v1/notebooks/test/threads", json={})
                assert t_resp.status_code == 201
                caddy_tid = t_resp.json()["id"]
                tok_resp = await caddy_client.post(
                    "/api/v1/notebooks/test/tokens",
                    json={"name": "via-caddy", "scopes": ["read"]},
                )
                assert tok_resp.status_code == 201
                caddy_token_id = tok_resp.json()["record"]["id"]

                caddy_sse = await _measure_sse_stream(caddy_client, caddy_tid, "stream_check")
                assert caddy_sse["first_delta_ms"] < caddy_sse["total_ms"] * 0.4
                assert caddy_sse["total_ms"] >= 500

                caddy_dav = await _exercise_webdav_30mb(
                    caddy_url,
                    joplin_creds["username"],
                    joplin_creds["password"],
                    "203.0.113.88",
                )
                await _exercise_mcp(caddy_url, mcp_token)
                caddy_disc_ms = await _verify_disconnect_propagates(caddy_client, caddy_tid)
            # 3. nginx in the same container (including a 100s slow stream).
            nginx_url = f"https://127.0.0.1:{nginx_https_port}"
            await _wait_http_ok(nginx_url)
            await _exercise_browser_cookie_session_and_write(nginx_url, "proxy-live-owner", "nginx")
            async with httpx.AsyncClient(
                base_url=nginx_url,
                headers={**auth_headers, "X-Forwarded-For": "198.51.100.99"},
                verify=False,
                timeout=180.0,
                trust_env=False,
                transport=httpx.AsyncHTTPTransport(local_address="127.0.0.2", verify=False),
            ) as nginx_client:
                t_resp = await nginx_client.post("/api/v1/notebooks/test/threads", json={})
                assert t_resp.status_code == 201
                nginx_tid = t_resp.json()["id"]
                tok_resp = await nginx_client.post(
                    "/api/v1/notebooks/test/tokens",
                    json={"name": "via-nginx", "scopes": ["read"]},
                )
                assert tok_resp.status_code == 201
                nginx_token_id = tok_resp.json()["record"]["id"]

                nginx_sse = await _measure_sse_stream(nginx_client, nginx_tid, "stream_check")
                assert nginx_sse["first_delta_ms"] < nginx_sse["total_ms"] * 0.4
                assert nginx_sse["total_ms"] >= 500

                nginx_dav = await _exercise_webdav_30mb(
                    nginx_url,
                    joplin_creds["username"],
                    joplin_creds["password"],
                    "198.51.100.99",
                )
                await _exercise_mcp(nginx_url, mcp_token)
                nginx_disc_ms = await _verify_disconnect_propagates(nginx_client, nginx_tid)

                # Slow >100-second answer stream through nginx without cutoff.
                slow_stats = await _measure_sse_stream(nginx_client, nginx_tid, "slow100")
                assert slow_stats["total_ms"] >= 100_000
                assert slow_stats["first_delta_ms"] < 10_000
        finally:
            _remove_container(proxy_name)

        # Verify forwarded client_ip values were recorded in audit_log.
        async with db.connection() as conn:
            entries = await audit.list_entries(conn, limit=200)
        for token_id in (caddy_token_id, nginx_token_id):
            entry = next(e for e in entries.items if e.target_id == token_id)
            assert entry.detail["client_ip"] == "127.0.0.2"

        summary = {
            "direct_sse": direct_stats,
            "caddy_sse": caddy_sse,
            "caddy_dav_30mb": caddy_dav,
            "caddy_disconnect_ms": caddy_disc_ms,
            "nginx_sse": nginx_sse,
            "nginx_dav_30mb": nginx_dav,
            "nginx_disconnect_ms": nginx_disc_ms,
            "nginx_slow_100s": slow_stats,
        }
        print(f"\nPROXY_LIVE_METRICS={json.dumps(summary)}")
