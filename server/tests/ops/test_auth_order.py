"""Actual Oracle token checks, all REST credential/readiness combinations."""

import base64
import json

import httpx
import pytest
from conftest import Sandbox
from pydantic import SecretStr
from test_api_exposure import OWNER, client_for, unreachable
from test_mcp_exposure import CALL, MCP

from glm.api.app import create_app
from glm.db.sql import execute, transaction
from glm.dto import TokenCreate
from glm.store import tokens


@pytest.mark.parametrize("state", ["unknown", "ready", "needs_migration", "unreachable"])
async def test_authentication_matrix(db: Sandbox, state: str, caplog) -> None:
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="matrix", scopes=["read", "joplin"]))
    if state == "needs_migration":
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update schema_migrations set checksum='unapplied' "
                "where version=(select max(version) from schema_migrations)",
            )
        db.registry.invalidate(db.slug)
    if state == "unreachable":
        unreachable(db)
    slug = {"unknown": "unknown", "unreachable": "offline"}.get(state, db.slug)
    responses = []
    async with client_for(db) as http:
        canonical = await http.get("/api/v1/notebooks/unknown/sources")
        canonical_mcp = await http.post("/mcp/unknown", json=CALL, headers=MCP)
        canonical_openai = await http.post(
            "/v1/chat/completions", json={"model": "unknown", "messages": []}
        )
        canonical_dav = await http.request("PROPFIND", "/dav/unknown/")
        for credential, value in [
            ("none", None),
            ("wrong", "x" * 64),
            ("token", token.token),
            ("owner", OWNER["Authorization"].split()[1]),
        ]:
            headers = {"Authorization": f"Bearer {value}"} if value else {}
            response = await http.get(f"/api/v1/notebooks/{slug}/sources", headers=headers)
            expected = 200 if state == "ready" and credential in {"token", "owner"} else 401
            if credential == "owner" and state != "ready":
                expected = {"unknown": 404, "needs_migration": 409, "unreachable": 503}[state]
            assert response.status_code == expected, response.text
            code = response.json().get("code")
            print(
                json.dumps(
                    {
                        "entry": "REST",
                        "credential": credential,
                        "state": state,
                        "status": response.status_code,
                        "code": code,
                    }
                )
            )
            if expected == 401:
                assert code == "unauthorized"
                assert response.content == canonical.content
                assert response.headers == canonical.headers
                responses.append((response.content, dict(response.headers)))
            # Every other notebook-token protocol: unknown/unverified/wrong all fail closed;
            # a verified token in a migration-pending notebook gets 503 readiness on gateways.
            if expected == 401:
                mcp = await http.post(f"/mcp/{slug}", json=CALL, headers={**MCP, **headers})
                openai = await http.post(
                    "/v1/chat/completions",
                    headers=headers,
                    json={"model": slug, "messages": [{"role": "user", "content": "hello"}]},
                )
                basic = (
                    {
                        "Authorization": "Basic "
                        + base64.b64encode(f"joplin:{value}".encode()).decode()
                    }
                    if value
                    else {}
                )
                dav = await http.request("PROPFIND", f"/dav/{slug}/", headers=basic)
                if state == "needs_migration" and credential == "token":
                    assert mcp.status_code == 503 and "notebook_needs_migration" in mcp.text
                    assert "retry-after" not in mcp.headers
                    assert (
                        openai.status_code == 503
                        and openai.json()["error"]["code"] == "notebook_needs_migration"
                    )
                    assert "retry-after" not in openai.headers
                    assert dav.status_code == 503 and "notebook_needs_migration" in dav.text
                    assert "retry-after" not in dav.headers
                else:
                    assert mcp.status_code == 401 and "unauthorized" in mcp.text
                    assert (
                        openai.status_code == 401
                        and openai.json()["error"]["code"] == "unauthorized"
                    )
                    assert dav.status_code == 401
                    for actual, baseline in [
                        (mcp, canonical_mcp),
                        (openai, canonical_openai),
                        (dav, canonical_dav),
                    ]:
                        assert actual.content == baseline.content
                        assert actual.headers == baseline.headers
        if state == "needs_migration":
            for secret in (token.token, "x" * 64):
                signed = await http.post(
                    "/api/v1/session", json={"token": secret}, headers={"X-GLM-Request": "1"}
                )
                assert signed.status_code == 401 and signed.json()["code"] == "unauthorized"

        assert len({body for body, _ in responses}) == 1
        assert all(headers == responses[0][1] for _, headers in responses)
    assert token.token not in caplog.text


async def test_failed_token_query_after_ready_is_unauthenticated(db: Sandbox, caplog) -> None:
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="race", scopes=["read", "joplin"]))
    assert (await db.registry.probe(db.slug)).state == "ready"
    # Real Oracle lookup failure after the cached readiness check, not a mocked driver.
    async with db.connection() as conn:
        await execute(conn, "alter table access_tokens rename to ops_tokens_unavailable")
    try:
        async with client_for(db) as http:
            for value in (token.token, "x" * 64):
                headers = {"Authorization": f"Bearer {value}"}
                response = await http.get("/api/v1/notebooks/test/sources", headers=headers)
                assert response.status_code == 401
                mcp = await http.post("/mcp/test", json=CALL, headers={**MCP, **headers})
                assert mcp.status_code == 401
                dav = await http.request("PROPFIND", "/dav/test/", auth=("user", value))
                assert dav.status_code == 401
                signed = await http.post(
                    "/api/v1/session", json={"token": value}, headers={"X-GLM-Request": "1"}
                )
                assert signed.status_code == 401
        assert token.token not in caplog.text
        assert "ORA-00942" in caplog.text
    finally:
        async with db.connection() as conn:
            await execute(conn, "alter table ops_tokens_unavailable rename to access_tokens")


async def test_owner_route_with_a_browser_session_that_cannot_be_checked(
    db: Sandbox, caplog
) -> None:
    """Owner routes refuse notebook-session claims even when the token cannot be checked."""
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="browser", scopes=["read"]))
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)

    def browser() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://test",
            headers={"X-GLM-Request": "1"},
        )

    async with browser() as anonymous:
        canonical = await anonymous.get("/api/v1/notebooks")
    assert canonical.status_code == 401
    async with browser() as http:
        signed = await http.post("/api/v1/session", json={"token": token.token})
        assert signed.status_code == 200
        refused = await http.get("/api/v1/notebooks")
        assert refused.status_code == 403 and refused.json()["code"] == "insufficient_scope"

        # Real Oracle lookup failure after the readiness check, not a mocked driver.
        async with db.connection() as conn:
            await execute(conn, "alter table access_tokens rename to ops_tokens_unavailable")
        try:
            failed = await http.get("/api/v1/notebooks")
            scoped_failed = await http.get("/api/v1/notebooks/test/sources")
        finally:
            async with db.connection() as conn:
                await execute(conn, "alter table ops_tokens_unavailable rename to access_tokens")
        assert failed.status_code == 403 and failed.json()["code"] == "insufficient_scope"
        assert scoped_failed.status_code == 401

        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update schema_migrations set checksum='unapplied' "
                "where version=(select max(version) from schema_migrations)",
            )
        db.registry.invalidate(db.slug)
        unready = await http.get("/api/v1/notebooks")
        assert unready.status_code == 403 and unready.json()["code"] == "insufficient_scope"
        assert (await http.get("/api/v1/notebooks/test/sources")).status_code == 401
    assert token.token not in caplog.text
