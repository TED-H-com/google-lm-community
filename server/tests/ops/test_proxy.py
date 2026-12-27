import httpx
import pytest
from conftest import Sandbox
from pydantic import SecretStr

from glm.api.app import create_app
from glm.db.sql import transaction
from glm.store import audit, tokens


@pytest.mark.parametrize(
    ("chain", "expected"),
    [
        ("203.0.113.9, invalid, 10.1.2.3", "10.1.2.3"),
        ("127.0.0.1, invalid, 10.1.2.3", "10.1.2.3"),
        ("203.0.113.9, , 10.1.2.3", "10.1.2.3"),
        ("203.0.113.9, 127.0.0.1%garbage, 10.1.2.3", "10.1.2.3"),
        ("spoof, 198.51.100.20, 10.1.2.3", "198.51.100.20"),
    ],
)
def test_proxy_stops_at_broken_forwarded_chain(chain: str, expected: str) -> None:
    from glm.ops.proxy import TrustedProxies

    assert TrustedProxies("127.0.0.1,10.0.0.0/8").resolve_client_ip(chain, "127.0.0.1") == expected


def test_mapped_network_trust_matches_ipv4() -> None:
    from glm.ops.proxy import TrustedProxies

    trusted = TrustedProxies("::ffff:10.0.0.0/104,::ffff:127.0.0.1/128")
    assert "10.2.3.4" in trusted
    assert "::ffff:10.2.3.4" in trusted
    assert "127.0.0.1" in trusted
    assert "192.0.2.1" not in trusted


async def test_direct_mapped_peer_has_canonical_client_key() -> None:
    from glm.ops.proxy import ProxyMiddleware, client_address

    async def endpoint(scope, receive, send):
        assert scope["client"][0] == "192.0.2.1"
        assert client_address.get() == "192.0.2.1"

    async def unused(*args):
        raise AssertionError("unexpected I/O")

    await ProxyMiddleware(endpoint, "127.0.0.1")(
        {"type": "http", "client": ("::ffff:192.0.2.1", 1234), "headers": []},
        unused,
        unused,
    )


async def test_trusted_proxy_resolves_client_ip_scheme_host_and_writes_audit_log(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1,10.10.0.0/16")
    monkeypatch.setenv("GLM_PUBLIC_URL", "")
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)

    transport = httpx.ASGITransport(app=app, client=("10.10.4.5", 54321))
    async with httpx.AsyncClient(transport=transport, base_url="http://internal:18520") as client:
        headers = {
            "Authorization": "Bearer test-owner",
            "X-Forwarded-For": "203.0.113.99, 198.51.100.42, 10.10.1.2",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "research.example.org",
        }
        # Trigger an audited write (creating a token writes to audit_log).
        created = await client.post(
            "/api/v1/notebooks/test/tokens",
            headers=headers,
            json={"name": "proxy-check", "scopes": ["read"]},
        )
        assert created.status_code == 201, created.text

        # Public URL on /connect must derive https://research.example.org from trusted headers.
        conn_help = await client.get("/api/v1/notebooks/test/connect", headers=headers)
        assert conn_help.status_code == 200, conn_help.text
        body = conn_help.json()
        assert body["mcp_url"] == "https://research.example.org/mcp/test"
        assert body["openai_url"] == "https://research.example.org/v1"

    await app.state.token_usage.close()

    async with db.connection() as conn:
        entries = await audit.list_entries(conn)
    token_entries = [e for e in entries.items if e.action == "token.create"]
    assert token_entries
    assert token_entries[-1].detail["client_ip"] == "198.51.100.42"


async def test_untrusted_peer_cannot_spoof_forwarded_headers(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1,::1")
    monkeypatch.setenv("GLM_PUBLIC_URL", "")
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)

    transport = httpx.ASGITransport(app=app, client=("192.0.2.55", 41111))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://direct-host:18520"
    ) as client:
        spoof_headers = {
            "Authorization": "Bearer test-owner",
            "X-Forwarded-For": "1.2.3.4",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "evil.example.com",
        }
        created = await client.post(
            "/api/v1/notebooks/test/tokens",
            headers=spoof_headers,
            json={"name": "untrusted-check", "scopes": ["read"]},
        )
        assert created.status_code == 201, created.text

        conn_help = await client.get("/api/v1/notebooks/test/connect", headers=spoof_headers)
        assert conn_help.status_code == 200
        assert conn_help.json()["mcp_url"] == "http://direct-host:18520/mcp/test"

    await app.state.token_usage.close()

    async with db.connection() as conn:
        entries = await audit.list_entries(conn)
    token_entries = [e for e in entries.items if e.action == "token.create"]
    assert token_entries
    assert token_entries[-1].detail["client_ip"] == "192.0.2.55"


async def test_sse_headers_and_joplin_route_alias(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1")
    file = db.path.parent / "models.toml"
    file.write_text('[profiles.test]\nprovider="fake"\n[defaults]\nchat="test"\nfast="test"\n')
    monkeypatch.setenv("GLM_MODELS_FILE", str(file))
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18520") as client:
        auth = {"Authorization": "Bearer test-owner"}
        thread = await client.post("/api/v1/notebooks/test/threads", headers=auth, json={})
        assert thread.status_code == 201
        tid = thread.json()["id"]

        async with client.stream(
            "POST",
            f"/api/v1/notebooks/test/threads/{tid}/messages",
            headers=auth,
            json={"content": "hello", "stream": True},
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers.get("x-accel-buffering") == "no"
            assert "no-cache" in resp.headers.get("cache-control", "")
            await resp.aread()

        # Verify /joplin/{nb} second door is gone while /dav/{nb} works
        enabled = await client.post("/api/v1/notebooks/test/joplin/enable", headers=auth)
        assert enabled.status_code == 200
        creds = enabled.json()
        basic = httpx.BasicAuth(creds["username"], creds["password"])
        alias_prop = await client.request(
            "PROPFIND",
            "/joplin/test/",
            auth=basic,
            headers={"Depth": "1"},
        )
        assert alias_prop.status_code != 207
        prop = await client.request(
            "PROPFIND",
            "/dav/test/",
            auth=basic,
            headers={"Depth": "1"},
        )
        assert prop.status_code == 207
        assert b"info.json" in prop.content

    await app.state.token_usage.close()
    async with db.connection() as conn, transaction(conn):
        all_tokens = await tokens.list_tokens(conn)
        assert any(t.last_used_at is not None for t in all_tokens.items)


async def test_ipv4_mapped_ipv6_peer_and_invalid_xff_entries(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.proxy import TrustedProxies

    tp = TrustedProxies("127.0.0.1,10.0.0.0/8")
    assert "::ffff:127.0.0.1" in tp
    assert "::ffff:10.1.2.3" in tp
    assert "::ffff:192.0.2.1" not in tp
    assert (
        tp.resolve_client_ip("not-an-ip, <script>, 198.51.100.77, 127.0.0.1", "127.0.0.1")
        == "198.51.100.77"
    )
    assert tp.resolve_client_ip("not-an-ip, 198.51.100.77", "127.0.0.1") == "198.51.100.77"
    assert tp.resolve_client_ip("garbage-only, another-non-ip", "127.0.0.1") == "127.0.0.1"
    assert (
        tp.resolve_client_ip("::ffff:198.51.100.88, ::ffff:127.0.0.1", "::ffff:127.0.0.1")
        == "198.51.100.88"
    )

    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebooks.example.com")
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)

    transport = httpx.ASGITransport(app=app, client=("::ffff:127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18520") as client:
        proxy_headers = {
            "X-Forwarded-For": "not-an-ip, 198.51.100.77",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "notebooks.example.com",
            "Origin": "https://notebooks.example.com",
            "X-GLM-Request": "1",
        }
        login = await client.post(
            "/api/v1/session",
            headers=proxy_headers,
            json={"token": "test-owner"},
        )
        assert login.status_code == 200, login.text
        assert login.json()["authenticated"] is True
        session_cookie = login.cookies["glm_session"]

        created = await client.post(
            "/api/v1/notebooks/test/tokens",
            headers={**proxy_headers, "Cookie": f"glm_session={session_cookie}"},
            json={"name": "cookie-write-via-mapped-ipv6", "scopes": ["read"]},
        )
        assert created.status_code == 201, created.text

    await app.state.token_usage.close()
    async with db.connection() as conn:
        entries = await audit.list_entries(conn)
    token_entries = [e for e in entries.items if e.action == "token.create"]
    assert token_entries[-1].detail["client_ip"] == "198.51.100.77"
