import asyncio
import base64
import secrets
import socket
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import Sandbox
from pydantic import SecretStr

from glm.api.app import create_app
from glm.browser.content import enrich_structure
from glm.browser.session import COOKIE, Claims, SessionSigner
from glm.browser.settings import BrowserSettings
from glm.db.sql import transaction
from glm.dto import TokenCreate
from glm.ops.doctor import Doctor
from glm.store import tokens


@pytest.mark.parametrize("owner_shape", ["ordinary", "publisher_prefix"])
async def test_failed_owner_attempts_share_a_bounded_delay_without_locking_out_valid_users(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, owner_shape: str
) -> None:
    owner = secrets.token_urlsafe(32)
    if owner_shape == "publisher_prefix":
        owner = tokens.INGEST_PREFIX + owner
    wrong = secrets.token_urlsafe(12)
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(owner)
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    app = create_app(registry=db.registry)
    waiting = asyncio.Event()
    slot_reused = asyncio.Event()
    release = asyncio.Event()
    delays: list[float] = []
    failed_tasks: set[asyncio.Task[httpx.Response]] = set()
    real_sleep = asyncio.sleep

    async def hold_failures(delay: float, result: object = None) -> object:
        if asyncio.current_task() in failed_tasks:
            delays.append(delay)
            if len(delays) == 4:
                waiting.set()
            if len(delays) == 5:
                slot_reused.set()
            await release.wait()
            return result
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", hold_failures)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        headers={"X-GLM-Request": "1"},
    ) as client:
        for _ in range(2):
            failed_tasks.add(
                asyncio.create_task(
                    client.get("/api/v1/openapi.json", headers={"Authorization": f"Bearer {wrong}"})
                )
            )
            failed_tasks.add(
                asyncio.create_task(client.post("/api/v1/session", json={"token": wrong}))
            )
        try:
            try:
                await asyncio.wait_for(waiting.wait(), 3)
            except TimeoutError:
                pytest.fail("failed bearer and session attempts did not enter a bounded delay")
            assert len(delays) == 4 and 0 < delays[0] <= 2
            assert all(delay == delays[0] for delay in delays)

            overflow_bearer = await client.get(
                "/api/v1/openapi.json", headers={"Authorization": f"Bearer {wrong}"}
            )
            overflow_session = await client.post("/api/v1/session", json={"token": wrong})
            assert overflow_bearer.status_code == 429
            assert overflow_session.status_code == 429
            assert overflow_bearer.headers["Retry-After"] == "1"
            assert overflow_bearer.json()["code"] == "authentication_throttled"

            owner_bearer = await client.get(
                "/api/v1/openapi.json", headers={"Authorization": f"Bearer {owner}"}
            )
            owner_session = await client.post("/api/v1/session", json={"token": owner})
            assert owner_bearer.status_code == owner_session.status_code == 200
            notebook_bearer = await client.get(
                f"/api/v1/notebooks/{db.slug}",
                headers={"Authorization": f"Bearer {reader.token}"},
            )
            notebook_session = await client.post("/api/v1/session", json={"token": reader.token})
            assert notebook_bearer.status_code == notebook_session.status_code == 200

            cancelled = failed_tasks.pop()
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
            replacement = asyncio.create_task(
                client.get("/api/v1/openapi.json", headers={"Authorization": f"Bearer {wrong}"})
            )
            failed_tasks.add(replacement)
            await asyncio.wait_for(slot_reused.wait(), 3)
            assert delays[-1] == delays[0]
        finally:
            release.set()
            results = await asyncio.gather(*failed_tasks, return_exceptions=True)
            await app.state.token_usage.drain()
    assert all(
        isinstance(result, httpx.Response) and result.status_code == 401 for result in results
    )


@pytest.mark.parametrize("shape", ["ordinary", "empty", "spaces", "unicode", "long", "glmi"])
async def test_owner_authentication_precedes_token_shape_rules(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    value = secrets.token_urlsafe(32)
    raw = {
        "ordinary": value,
        "empty": "",
        "spaces": " " + tokens.INGEST_PREFIX + "inner space " + value + " ",
        "unicode": tokens.INGEST_PREFIX + "資料" + value,
        "long": secrets.token_urlsafe(800),
        "glmi": tokens.INGEST_PREFIX + value,
    }[shape]
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty registry\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_AUTH_DISABLED", "false")
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebooks.example.com")
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("GLM_OWNER_TOKEN", raw)
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(raw)
    app = create_app(registry=db.registry)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    monkeypatch.setenv("GLM_HOST", "127.0.0.1")
    monkeypatch.setenv("GLM_PORT", str(port))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={"X-GLM-Request": "1"},
            timeout=10.0,
            trust_env=False,
        ) as client:
            if shape == "empty":
                assert db.registry.settings.owner_token is None
                for candidate in ("", "   "):
                    db.registry.settings.owner_token = SecretStr(candidate)
                    assert db.registry.settings.owner_token is None
                owner_response = await client.get(
                    "/api/v1/openapi.json", headers=[(b"authorization", b"Bearer")]
                )
                notebooks_response = await client.get(
                    "/api/v1/me/notebooks", headers=[(b"authorization", b"Bearer")]
                )
                basic_api = await client.get(
                    "/api/v1/openapi.json", auth=httpx.BasicAuth("owner", "")
                )
                basic_dav = await client.request(
                    "PROPFIND", f"/dav/{db.slug}/", auth=httpx.BasicAuth("owner", "")
                )
                session_empty = await client.post("/api/v1/session", json={"token": ""})
                session_spaces = await client.post("/api/v1/session", json={"token": "   "})
                assert (
                    owner_response.status_code,
                    notebooks_response.status_code,
                    basic_api.status_code,
                    basic_dav.status_code,
                    session_empty.status_code,
                    session_spaces.status_code,
                ) == (401, 401, 401, 401, 401, 401)
                report = await Doctor().run()
                checks = {item.id: item.status for item in report.checks if item.notebook is None}
                assert checks["service.authentication"] == "failure"
                assert checks["service.owner_token_length"] == "ok"
                assert checks["service.api"] == "failure"
            else:
                effective = raw.strip()
                assert db.registry.settings.owner_token is not None
                assert db.registry.settings.owner_token.get_secret_value() == effective
                authorization = [(b"authorization", b"Bearer " + effective.encode("utf-8"))]
                owner_response = await client.get("/api/v1/openapi.json", headers=authorization)
                notebooks_response = await client.get("/api/v1/me/notebooks", headers=authorization)
                session_response = await client.post("/api/v1/session", json={"token": effective})
                basic_encoded = base64.b64encode(b"owner:" + effective.encode("utf-8"))
                dav_response = await client.request(
                    "PROPFIND",
                    f"/dav/{db.slug}/",
                    headers=[(b"authorization", b"Basic " + basic_encoded)],
                )
                assert (
                    owner_response.status_code,
                    notebooks_response.status_code,
                    session_response.status_code,
                    dav_response.status_code,
                ) == (200, 200, 200, 401)
                if shape == "spaces":
                    untrimmed = await client.post("/api/v1/session", json={"token": raw})
                    collapsed = await client.post(
                        "/api/v1/session", json={"token": effective.replace(" ", "")}
                    )
                    assert untrimmed.status_code == 401
                    assert collapsed.status_code == 403
                report = await Doctor().run()
                checks = {item.id: item.status for item in report.checks if item.notebook is None}
                assert checks["service.authentication"] == "ok"
                assert checks["service.api"] == "ok"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        await app.state.token_usage.drain()


async def test_dav_recognizes_owner_before_publisher_prefix(db: Sandbox) -> None:
    passwords = (
        tokens.INGEST_PREFIX + secrets.token_urlsafe(32),
        secrets.token_urlsafe(32),
    )
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)
    statuses: list[int] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        for password in passwords:
            db.registry.settings.owner_token = SecretStr(password)
            encoded = base64.b64encode(b"owner:" + password.encode()).decode()
            response = await client.request(
                "PROPFIND",
                "/dav/test",
                headers={"Authorization": "Basic " + encoded},
            )
            statuses.append(response.status_code)
    assert statuses == [401, 401]


@pytest.mark.parametrize("target", ["restricted_api", "restricted_dav", "dav"])
async def test_failed_basic_owner_guesses_are_delayed_and_throttled(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    owner = tokens.INGEST_PREFIX + secrets.token_urlsafe(32)
    wrong = secrets.token_urlsafe(12)
    if target.startswith("restricted"):
        wrong = tokens.INGEST_PREFIX + wrong
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(owner)
    app = create_app(registry=db.registry)
    path = "/api/v1/openapi.json" if target == "restricted_api" else f"/dav/{db.slug}/"
    method = "GET" if target == "restricted_api" else "PROPFIND"
    failed_tasks: set[asyncio.Task[httpx.Response]] = set()
    exact_tasks: set[asyncio.Task[httpx.Response]] = set()
    waiting, release = asyncio.Event(), asyncio.Event()
    delays: list[float] = []
    exact_delays: list[float] = []
    real_sleep = asyncio.sleep

    async def hold_failures(delay: float, result: object = None) -> object:
        task = asyncio.current_task()
        if task in failed_tasks:
            delays.append(delay)
            if len(delays) == 4:
                waiting.set()
            await release.wait()
            return result
        if task in exact_tasks:
            exact_delays.append(delay)
            return result
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", hold_failures)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        for _ in range(4):
            failed_tasks.add(
                asyncio.create_task(
                    client.request(method, path, auth=httpx.BasicAuth("owner", wrong))
                )
            )
        try:
            try:
                await asyncio.wait_for(waiting.wait(), 5)
            except TimeoutError:
                pytest.fail("wrong Basic owner guesses did not enter the bounded delay")
            assert len(delays) == 4 and all(0 < delay <= 2 for delay in delays)
            overflow = await client.request(method, path, auth=httpx.BasicAuth("owner", wrong))
            assert overflow.status_code == 429
            assert overflow.json()["code"] == "authentication_throttled"
            assert overflow.headers["Retry-After"] == "1"
            # Basic owner credentials bypass the publisher-prefix gate. These routes
            # still reject Basic as an API login / require a DAV notebook token.
            exact_task = asyncio.create_task(
                client.request(method, path, auth=httpx.BasicAuth("owner", owner))
            )
            exact_tasks.add(exact_task)
            exact = await exact_task
            assert exact.status_code == 401
            assert exact_delays == []
        finally:
            release.set()
            results = await asyncio.gather(*failed_tasks, return_exceptions=True)
            exact_after_task = asyncio.create_task(
                client.request(method, path, auth=httpx.BasicAuth("owner", owner))
            )
            exact_tasks.add(exact_after_task)
            exact_after = await exact_after_task
            assert exact_after.status_code == 401
            assert exact_delays == []
            await app.state.token_usage.drain()
    expected = 403 if target.startswith("restricted") else 401
    assert all(
        isinstance(result, httpx.Response) and result.status_code == expected for result in results
    )


async def test_other_signin_validation_responses_are_unchanged(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    cases = [
        (
            {"token": "", "notebook": ""},
            "body.notebook: String should have at least 1 character",
        ),
        (
            {"token": "", "extra": True},
            "body.extra: Extra inputs are not permitted",
        ),
        (
            {"token": 123, "notebook": ""},
            "body.token: Input should be a valid string; "
            "body.notebook: String should have at least 1 character",
        ),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        headers={"X-GLM-Request": "1"},
    ) as client:
        for token in ("", "   ", "x" * 1025):
            unauth = await client.post("/api/v1/session", json={"token": token})
            assert unauth.status_code == 401
        for body, detail in cases:
            result = await client.post("/api/v1/session", json=body)
            assert result.status_code == 422
            assert result.json()["detail"] == detail


async def test_owner_authentication_requires_exact_bearer(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    authorization = [(b"authorization", b"Bearer  owner ")]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        owner_response = await client.get("/api/v1/openapi.json", headers=authorization)
        notebooks_response = await client.get("/api/v1/me/notebooks", headers=authorization)
    assert (owner_response.status_code, notebooks_response.status_code) == (401, 401)


async def test_failed_bearer_delay_covers_protocols_and_publisher_restrictions(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(secrets.token_urlsafe(32))
    wrong = secrets.token_urlsafe(12)
    restricted = tokens.INGEST_PREFIX + wrong
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def observe_delay(delay: float, result: object = None) -> object:
        if delay > 0:
            delays.append(delay)
            return result
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", observe_delay)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        headers={"X-GLM-Request": "1"},
    ) as client:
        requests = [
            ("GET", "/api/v1/me/notebooks", wrong, 401),
            ("GET", "/v1/models", wrong, 401),
            ("GET", "/mcp", wrong, 401),
            ("GET", "/api/v1/openapi.json", restricted, 403),
        ]
        observed: list[tuple[bool, int]] = []
        for method, path, credential, status in requests:
            before = len(delays)
            result = await client.request(
                method, path, headers={"Authorization": f"Bearer {credential}"}
            )
            observed.append((result.status_code == status, len(delays) - before))
        before = len(delays)
        result = await client.post("/api/v1/session", json={"token": restricted})
        observed.append((result.status_code == 403, len(delays) - before))
        assert all(status for status, _ in observed)
        assert sum(count for _, count in observed) == 5
        assert observed == [(True, 1)] * 5
        assert all(0 < delay <= 2 for delay in delays)


async def test_notebook_session_cannot_forge_owner_without_session_secret(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GLM_SESSION_SECRET", raising=False)
    owner = "owner-guess-for-session-test"
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(owner)
    async with db.connection() as conn, transaction(conn):
        created = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))

    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        headers={"X-GLM-Request": "1"},
    ) as client:
        signed_in = await client.post("/api/v1/session", json={"token": created.token})
        assert signed_in.status_code == 200
        assert (await client.get("/api/v1/openapi.json")).status_code == 403

        # The former fallback used the owner token itself as the session secret.
        guessed = SessionSigner(BrowserSettings(session_secret=SecretStr(owner)), owner)
        forged = guessed.encode(
            Claims(kind="owner", actor="user:owner", expires=int(time.time()) + 60)
        )
        client.cookies.set(COOKIE, forged, domain="testserver.local", path="/")
        assert (await client.get("/api/v1/openapi.json")).status_code == 401


def test_session_signer_restart_and_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GLM_SESSION_SECRET", raising=False)
    owner = "owner-for-session-test"
    claims = Claims(kind="owner", actor="user:owner", expires=int(time.time()) + 60)
    ephemeral = BrowserSettings(session_secret=None)
    first = SessionSigner(ephemeral, owner)
    second = SessionSigner(ephemeral, owner)
    assert second.decode(first.encode(claims)) is None

    configured = BrowserSettings(session_secret=SecretStr("independent-test-secret"))
    first = SessionSigner(configured, owner)
    second = SessionSigner(configured, owner)
    cookie = first.encode(claims)
    assert second.decode(cookie) == claims
    assert SessionSigner(configured, "rotated-owner").decode(cookie) is None
    no_owner_cookie = SessionSigner(configured, None).encode(claims)
    assert SessionSigner(configured, "").decode(no_owner_cookie) == claims
    assert SessionSigner(configured, "   ").decode(no_owner_cookie) == claims
    assert SessionSigner(configured, f"  {owner}  ").decode(cookie) == claims
    assert SessionSigner(configured, None).decode(cookie) is None


async def test_browser_owner_cookie_and_csrf(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("browser-owner")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        unauth = (await client.get("/api/v1/session")).json()
        assert unauth["authenticated"] is False and unauth["scopes"] == []
        assert (
            await client.post("/api/v1/session", json={"token": "browser-owner"})
        ).status_code == 403
        client.headers["X-GLM-Request"] = "1"
        assert (await client.post("/api/v1/session", json={"token": "wrong"})).status_code == 401
        result = await client.post("/api/v1/session", json={"token": "browser-owner"})
        assert result.status_code == 200
        assert set(result.json()["scopes"]) >= {"read", "write", "jobs", "tokens"}
        assert set((await client.get("/api/v1/session")).json()["scopes"]) >= {
            "read",
            "write",
            "jobs",
            "tokens",
        }
        cookie = result.headers["set-cookie"]
        assert all(flag in cookie for flag in ["HttpOnly", "SameSite=strict", "Secure", "Path=/"])
        assert "browser-owner" not in cookie and result.headers["cache-control"] == "no-store"
        assert (await client.get("/api/v1/notebooks")).status_code == 200
        assert (await client.get("/api/v1/notebook-storage")).json()["test"]["quota_bytes"] > 0
        assert (
            await client.patch("/api/v1/notebooks/test", json={"title": "Browser"})
        ).status_code == 200
        del client.headers["X-GLM-Request"]
        assert (
            await client.patch("/api/v1/notebooks/test", json={"title": "Forged"})
        ).status_code == 403
        client.headers["X-GLM-Request"] = "1"
        for headers in [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}]:
            assert (
                await client.patch(
                    "/api/v1/notebooks/test", json={"title": "Forged"}, headers=headers
                )
            ).status_code == 403
        assert (await client.get("/api/v1/notebooks/test")).json()["title"] == "Browser"
        # An explicit bearer remains authoritative and does not require browser headers.
        client.headers.pop("X-GLM-Request")
        client.headers["Authorization"] = "Bearer browser-owner"
        assert (
            await client.patch("/api/v1/notebooks/test", json={"title": "Bearer"})
        ).status_code == 200
        client.headers["Authorization"] = "Bearer wrong"
        assert (await client.get("/api/v1/notebooks")).status_code == 401
        client.headers.pop("Authorization")
        client.headers["X-GLM-Request"] = "1"
        assert (await client.delete("/api/v1/session")).status_code == 204
        assert (await client.get("/api/v1/session")).json()["authenticated"] is False
        assert (await client.get("/api/v1/notebooks")).status_code == 401
        expired = app.state.browser_signer.encode(
            Claims(kind="owner", actor="user:owner", expires=int(time.time()) - 1)
        )
        for value in [expired, expired + "forged", "bad.cookie"]:
            client.cookies.set(COOKIE, value)
            assert (await client.get("/api/v1/notebooks")).status_code == 401


async def test_browser_notebook_token_revocation(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("browser-owner")
    async with db.connection() as conn, transaction(conn):
        created = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        response = await client.post("/api/v1/session", json={"token": created.token})
        assert response.status_code == 200 and response.json()["notebook"] == "test"
        assert response.json()["scopes"] == ["read"]
        assert (await client.get("/api/v1/session")).json()["scopes"] == ["read"]
        assert (await client.get("/api/v1/notebooks/test")).status_code == 200
        assert (await client.get("/api/v1/notebooks")).status_code == 403
        assert (await client.get("/api/v1/notebooks/other")).status_code == 401
        assert (
            await client.patch("/api/v1/notebooks/test", json={"title": "denied"})
        ).status_code == 403
        async with db.connection() as conn, transaction(conn):
            await tokens.revoke(conn, created.record.id)
        assert (await client.get("/api/v1/notebooks/test")).status_code == 401
        assert (await client.get("/api/v1/session")).json()["authenticated"] is False
        assert (await client.get("/api/v1/notebooks")).status_code == 403

        # Read+write notebook token allows reads and writes on its notebook,
        # but not owner/tokens endpoints.
        async with db.connection() as conn, transaction(conn):
            rw_created = await tokens.create(
                conn, TokenCreate(name="writer", scopes=["read", "write"])
            )
        rw_res = await client.post("/api/v1/session", json={"token": rw_created.token})
        assert rw_res.status_code == 200 and rw_res.json()["notebook"] == "test"
        assert rw_res.json()["scopes"] == ["read", "write"]
        assert (await client.get("/api/v1/session")).json()["scopes"] == ["read", "write"]
        assert (
            await client.patch("/api/v1/notebooks/test", json={"description": "Updated by writer"})
        ).status_code == 200
        note_res = await client.post(
            "/api/v1/notebooks/test/notes",
            json={"title": "Writer note", "text": "Written with rw token"},
        )
        assert note_res.status_code in (200, 201, 202)
        assert (
            await client.post(
                "/api/v1/notebooks/test/tokens",
                json={"name": "escalate", "scopes": ["read"]},
            )
        ).status_code == 403
        assert (await client.get("/api/v1/notebooks")).status_code == 403
        assert (await client.get("/api/v1/cloud/profiles")).status_code == 403
        response = await client.get(
            "/api/v1/notebooks/test/archive/restore",
            headers={"Authorization": f"Bearer {rw_created.token}"},
        )
        # The same token as a bearer is not looked up on an owner-only route. A signed
        # notebook session is also refused there without checking its token.
        assert response.status_code == 401


async def test_static_delivery(db: Sandbox, tmp_path: Path, monkeypatch) -> None:
    dist = tmp_path / "web"
    dist.mkdir()
    (dist / "assets").mkdir()
    (dist / "index.html").write_text("<!doctype html><title>Workspace</title>")
    (dist / "assets" / "app-abcdefgh.js").write_text("const app = true;")
    monkeypatch.setenv("GLM_WEB_DIST", str(dist))
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/api/v1/session")).json()["auth_disabled"] is True
        for path in ["/", "/n/test/settings", "/index.html"]:
            result = await client.get(path)
            assert result.status_code == 200 and "Workspace" in result.text
            assert result.headers["cache-control"] == "no-store"
            assert "script-src 'self'" in result.headers["content-security-policy"]
            assert "frame-ancestors 'none'" in result.headers["content-security-policy"]
        asset = await client.get("/assets/app-abcdefgh.js")
        assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
        assert (await client.head("/n/test")).content == b""
        for path in [
            "/api/missing",
            "/api",
            "/mcp/missing",
            "/assets/missing.js",
            "/%2e%2e/secret",
        ]:
            result = await client.get(path)
            assert result.status_code == 404 and "Workspace" not in result.text
        # /dav belongs to the Joplin gateway, which never answers 404 for an unknown
        # notebook (a sync client would read that as "deleted") and asks for credentials
        # before it says anything else; the application page must never be served there.
        result = await client.get("/dav/x")
        assert result.status_code == 401 and "Workspace" not in result.text
        assert (await client.get("/api/v1/health")).json() == {"status": "ok"}
    (dist / "index.html").unlink()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert "make web" in (await client.get("/")).text


async def test_index_symlink_outside_the_distribution_is_not_served(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "web"
    outside = tmp_path / "outside"
    dist.mkdir()
    outside.mkdir()
    marker = "SYNTHETIC_INDEX_OUTSIDE"
    secret = outside / "secret.html"
    secret.write_text(f"<!doctype html><title>{marker}</title>")
    (dist / "assets").mkdir()
    (dist / "assets" / "app-abcdefgh.js").write_text("const app = true;")
    (dist / "index.html").symlink_to(secret)
    inside = dist / "inside.html"
    inside.write_text("<!doctype html><title>Inside</title>")
    monkeypatch.setenv("GLM_WEB_DIST", str(dist))
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/", "/notebook/history"):
            result = await client.get(path)
            assert marker not in result.text
            assert "make web" in result.text
        direct = await client.get("/index.html")
        assert direct.status_code == 404
        assert marker not in direct.text
        asset = await client.get("/assets/app-abcdefgh.js")
        assert asset.status_code == 200 and "const app = true;" in asset.text
    (dist / "index.html").unlink()
    (dist / "index.html").symlink_to(inside)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/", "/notebook/history", "/index.html"):
            result = await client.get(path)
            assert result.status_code == 200
            assert "Inside" in result.text
            assert marker not in result.text


@pytest.mark.parametrize("path", ["/assets/app-abcdefgh.js", "/history", "/index.html"])
async def test_index_symlink_loop_does_not_break_safe_assets_or_fallback(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    dist = tmp_path / "web"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "app-abcdefgh.js").write_text("const app = true;")
    (dist / "assets" / "loop.js").symlink_to("loop.js")
    (dist / "index.html").symlink_to("index.html")
    monkeypatch.setenv("GLM_WEB_DIST", str(dist))
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.get(path)
        looping_asset = await client.get("/assets/loop.js")
    assert response.status_code == 200
    assert looping_asset.status_code == 404
    if path.startswith("/assets/"):
        assert response.text == "const app = true;"
        assert "immutable" in response.headers["cache-control"]
    else:
        assert "make web" in response.text


def test_enrich_structure_sections_and_open_fence() -> None:
    md_doc = "# 1. Intro\n\n```sh\n# inside code fence\nline 2\n```\n\n## 1.1 Sub\n\nBody\n"
    fence_inner_offset = md_doc.index("# inside code fence")
    after_fence_offset = md_doc.index("## 1.1 Sub")

    s_inside = enrich_structure(
        text=md_doc,
        start=fence_inner_offset,
        structure={"units": [{"index": 1, "char_start": 0, "char_end": len(md_doc)}]},
        extractor="markdown-v1",
    )
    assert s_inside["format"] == "markdown"
    assert s_inside["open_fence"] == "```"
    sections = s_inside["sections"]
    assert isinstance(sections, list) and len(sections) == 2
    assert sections[0]["heading"] == "1. Intro"
    assert sections[1]["heading"] == "1.1 Sub"
    assert sections[1]["path"] == "1. Intro > 1.1 Sub"

    s_after = enrich_structure(
        text=md_doc,
        start=after_fence_offset,
        structure=None,
        raw_media_type="text/markdown",
    )
    assert s_after["open_fence"] is None

    s_plain = enrich_structure(
        text="# comment in script\na | b | c\n",
        start=10,
        structure=None,
        raw_media_type="text/plain",
    )
    assert s_plain["format"] == "plain"
    assert s_plain["open_fence"] is None
    assert "sections" not in s_plain

    # Versioned extractors (-v2, html-v3, +ocr-v1, vision-ocr-v1)
    assert enrich_structure("# h\n", 0, None, extractor="plain-v2")["format"] == "plain"
    assert enrich_structure("# h\n", 0, None, extractor="vision-ocr-v1")["format"] == "plain"
    assert enrich_structure("# h\n", 0, None, extractor="pdfium-v2+ocr-v1")["format"] == "plain"
    assert enrich_structure("# h\n", 0, None, extractor="markdown-v2")["format"] == "markdown"
    assert enrich_structure("# h\n", 0, None, extractor="docx-v2")["format"] == "markdown"
    assert enrich_structure("# h\n", 0, None, extractor="html-v3")["format"] == "markdown"

    # Closing fence line with trailing info-string text does NOT close an open fence
    nested_fence_doc = "````markdown\n````python\nstill in fence\n````\nafter\n"
    still_in_offset = nested_fence_doc.index("still in fence")
    after_nested_offset = nested_fence_doc.index("after")
    assert (
        enrich_structure(nested_fence_doc, still_in_offset, None, extractor="markdown-v2")[
            "open_fence"
        ]
        == "````"
    )
    assert (
        enrich_structure(nested_fence_doc, after_nested_offset, None, extractor="markdown-v2")[
            "open_fence"
        ]
        is None
    )


def test_enrich_structure_mid_line_window_boundaries_and_codepoints() -> None:
    doc = (
        "前導文字 🌿𠮷 討論 # Mid-line hash not heading\n"
        "段落二 🌿𠮷 說明 ```python mid-line fence-like\n"
        "## Real Heading\n"
        "| Col 1 | Col 2 |\n"
        "| --- | not a delimiter\n"
    )
    assert len("🌿") == 1
    assert len("𠮷") == 1

    mid_hash = doc.index("# Mid-line hash")
    s_mid_hash = enrich_structure(doc, mid_hash, None, extractor="markdown-v2", end=len(doc))
    assert s_mid_hash["starts_mid_line"] is True
    assert s_mid_hash["ends_mid_line"] is False
    assert s_mid_hash["open_fence"] is None
    assert [sec["heading"] for sec in s_mid_hash["sections"]] == ["Real Heading"]
    assert s_mid_hash["sections"][0]["char_start"] == doc.index("## Real Heading")

    mid_fence = doc.index("```python mid-line")
    s_mid_fence = enrich_structure(doc, mid_fence, None, extractor="markdown-v2", end=len(doc))
    assert s_mid_fence["starts_mid_line"] is True
    assert s_mid_fence["ends_mid_line"] is False
    assert s_mid_fence["open_fence"] is None

    line_start = doc.index("## Real Heading")
    mid_end = doc.index("not a delimiter")
    s_line_start_mid_end = enrich_structure(
        doc, line_start, None, extractor="markdown-v2", end=mid_end
    )
    assert s_line_start_mid_end["starts_mid_line"] is False
    assert s_line_start_mid_end["ends_mid_line"] is True

    s_zero = enrich_structure(doc, 0, None, extractor="markdown-v2", end=doc.index("\n") + 1)
    assert s_zero["starts_mid_line"] is False
    assert s_zero["ends_mid_line"] is False


async def test_cloud_stopped_error_and_clearing_note_title(db: Sandbox, monkeypatch) -> None:
    from glm.cloud.models import CloudConnection
    from glm.db.registry import DatabaseConfig
    from glm.dto import DatabaseInfo
    from glm.ingest import service as ingest_service

    cfg = DatabaseConfig(
        dsn="127.0.0.1:1/nope",
        user="u",
        password=SecretStr("p"),
        cloud=CloudConnection(
            profile="DEFAULT",
            region="us-ashburn-1",
            database_id="ocid1.autonomousdatabase.oc1..x",
            compartment_id="ocid1.compartment.oc1..x",
            autostart=False,
        ),
    )

    async def fake_probe(slug: str, *, include_counts: bool = False) -> DatabaseInfo:
        return DatabaseInfo(slug=slug, state="unreachable", error="Database connection timed out.")

    async def fake_hint(slug: str, config: DatabaseConfig) -> tuple[str, str]:
        return ("STOPPED", "Stopped with glm cloud stop; run glm cloud start archive")

    monkeypatch.setattr(db.registry, "probe", fake_probe)
    monkeypatch.setattr(db.registry, "_cloud_hint", fake_hint)

    info = await db.registry._list_entry("archive", cfg)
    assert info.cloud_state == "STOPPED"
    assert info.error == "Stopped with glm cloud stop; run glm cloud start archive"

    from glm.cloud.models import CloudError, ProfileInfo
    from glm.cloud.service import CloudService

    async def failed_start(*args, **kwargs):
        raise CloudError("A previous request failed in PROVISIONING")

    monkeypatch.setattr(CloudService, "change_state", failed_start)
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/notebooks/archive/cloud/start")
    assert response.status_code == 409
    assert response.json()["code"] == "cloud_start_failed"
    # The command response carries its error. Registry readiness stays current,
    # with the same meaning before and after a process restart.
    after = await db.registry._list_entry("archive", cfg)
    assert after.error == info.error
    assert ProfileInfo(profile="unknown").free_limit is None

    # Clearing an explicit note title removes title_origin="given" so ingestion can derive a title
    from glm.dto import SourceCreate
    from glm.store import ingestion

    async with db.connection() as conn:
        created_res = await ingest_service.create(
            conn,
            SourceCreate(
                kind="note",
                title="Explicit Title",
                media_type="text/markdown",
                metadata={"title_origin": "given"},
                created_by="user:owner",
            ),
            b"Initial text",
        )
        created = created_res["source"]
        assert created["title"] == "Explicit Title"
        raw_before = await ingestion.lock_source(conn, created["id"])
        assert raw_before["metadata"].get("title_origin") == "given"

        edited_res = await ingest_service.edit(
            conn,
            created["id"],
            text="# Derived Heading\n\nBody text",
            title=None,
            actor="user:owner",
            title_supplied=True,
        )
        edited = edited_res["source"]
        assert edited["title"] is None
        raw_after = await ingestion.lock_source(conn, created["id"])
        assert "title_origin" not in raw_after["metadata"]


async def test_archive_restore_clear_endpoint(db: Sandbox) -> None:
    from glm.store import archive as archive_store
    from glm.store import tokens

    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("owner-secret")
    async with db.connection() as conn:
        rw = await tokens.create(conn, TokenCreate(name="rw", scopes=["read", "write"]))
        await conn.commit()

    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            owner_hdr = {"Authorization": "Bearer owner-secret"}
            rw_hdr = {"Authorization": f"Bearer {rw.token}"}

            # 1. Mark with dropped=False (intact schema before drop_schema)
            async with db.connection() as conn:
                await archive_store.set_mark(
                    conn,
                    restore_id="01JCLEARINTACT000000000000",
                    state="failed",
                    phase="preparing",
                    actor="user:owner",
                    archive={"file": "backup.glma", "notebook_title": "Backup"},
                    target={"dropped": False},
                )
            db.registry.invalidate(db.slug)

            # Non-owner token is rejected
            r_tok = await client.post(
                f"/api/v1/notebooks/{db.slug}/archive/restore-clear", headers=rw_hdr
            )
            assert r_tok.status_code in (401, 403)

            # Owner clears intact restore mark and notebook returns to ready
            r_clear = await client.post(
                f"/api/v1/notebooks/{db.slug}/archive/restore-clear", headers=owner_hdr
            )
            assert r_clear.status_code == 200, r_clear.text
            assert r_clear.json()["cleared"] is True
            r_nb = await client.get(f"/api/v1/notebooks/{db.slug}", headers=owner_hdr)
            assert r_nb.status_code == 200

            # 2. Mark with dropped=True in phase='loading' refuses restore-clear
            # with 409 restore_incomplete
            async with db.connection() as conn:
                await archive_store.set_mark(
                    conn,
                    restore_id="01JCLEARDROPPED00000000000",
                    state="failed",
                    phase="loading",
                    actor="user:owner",
                    archive={"file": "backup.glma", "notebook_title": "Backup"},
                    target={"dropped": True},
                )
            db.registry.invalidate(db.slug)
            r_refused = await client.post(
                f"/api/v1/notebooks/{db.slug}/archive/restore-clear", headers=owner_hdr
            )
            assert r_refused.status_code == 409
            assert r_refused.json()["code"] == "restore_incomplete"

            # Clean up mark
            async with db.connection() as conn:
                await archive_store.clear_mark(conn)
                await conn.commit()
            db.registry.invalidate(db.slug)
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_clear_failed_final_migration_without_new_running_lease(db: Sandbox) -> None:
    from glm.store import archive as archive_store

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with db.connection() as conn:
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
    db.registry.invalidate(db.slug)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        result = await client.post("/api/v1/notebooks/test/archive/restore-clear")
        assert result.status_code == 200, result.text
        assert result.json()["cleared"] is True
        assert (await client.get("/api/v1/notebooks/test")).status_code == 200

        # A real active final migration must still refuse clearing.
        async with db.connection() as conn:
            await archive_store.set_mark(
                conn,
                restore_id="01J00000000000000000000001",
                state="migrating",
                phase="migrating",
                actor="user:owner",
                archive={},
                target={"dropped": True},
            )
        active = await client.post("/api/v1/notebooks/test/archive/restore-clear")
        assert active.status_code == 409
        assert active.json()["code"] == "restore_running"


async def test_index_html_boot_script_csp_hash(tmp_path: Path) -> None:
    import base64
    import hashlib
    import re

    from fastapi import FastAPI

    from glm.browser.static import install

    source = (Path(__file__).parents[2] / "web" / "index.html").read_text()
    app = FastAPI()
    install(app, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for notice in ("Application could not start", "Startup notice changed after a rebuild"):
            # The deployed distribution can differ from source and can be rebuilt in place.
            (tmp_path / "index.html").write_text(
                source.replace("Application could not start", notice)
            )
            for route in ("/", "/index.html", "/n/test/settings"):
                response = await client.get(route)
                scripts = re.findall(r"<script>([\s\S]*?)</script>", response.text)
                assert len(scripts) == 1
                digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
                assert f"'sha256-{digest}'" in response.headers["content-security-policy"]
                assert (
                    "'unsafe-inline'"
                    not in response.headers["content-security-policy"]
                    .split("script-src ")[1]
                    .split(";")[0]
                )
                assert notice in response.text


def test_content_window_preserves_extractor_metadata_and_wire_offsets() -> None:
    from glm.ingest.api_models import ContentStructure, ContentView

    text = "前🌿𠮷文字 # heading\nnext line"
    start, stop = text.index("#"), len(text)
    for extractor, format_ in (("markdown-v2", "markdown"), ("plain-v2", "plain")):
        original = {
            "units": [{"page": 1, "char_start": 0, "char_end": len(text)}],
            "custom": {"keep": True},
        }
        structure = enrich_structure(text, start, original, extractor, end=stop)
        result = ContentView(
            source_id="01J00000000000000000000000",
            version=1,
            start=start,
            end=stop,
            total_chars=len(text),
            text=text[start:stop],
            structure=ContentStructure.model_validate(structure),
        ).model_dump()
        assert result["text"] == text[start:stop]
        assert (result["start"], result["end"]) == (start, stop)
        assert result["structure"]["format"] == format_
        assert result["structure"]["starts_mid_line"] is True
        assert result["structure"]["units"] == original["units"]
        assert result["structure"]["custom"] == {"keep": True}
        assert "starts_mid_line" not in original
