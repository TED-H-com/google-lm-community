"""Credentials first at /mcp and /v1, as for every notebook path (docs/API.md)."""

import httpx
import pytest
from conftest import Sandbox
from test_api_exposure import BOGUS, OWNER, client_for, unreachable

from glm.db.sql import execute, transaction
from glm.dto import TokenCreate
from glm.store import tokens

MCP = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


async def test_unknown_and_known_notebooks_look_the_same_without_credentials(db: Sandbox):
    async with client_for(db) as client:
        answers = set()
        for slug in ("test", "no-such-notebook"):
            for headers in ({}, BOGUS):
                response = await client.post(f"/mcp/{slug}", json=CALL, headers={**MCP, **headers})
                answers.add((response.status_code, response.text))
                completion = await client.post(
                    "/v1/chat/completions",
                    json={"model": slug, "messages": [{"role": "user", "content": "hi"}]},
                    headers=headers,
                )
                answers.add((completion.status_code, completion.json()["error"]["code"]))
        assert {status for status, _ in answers} == {401}, answers
        for headers in ({}, BOGUS):
            assert (await client.get("/v1/models", headers=headers)).status_code == 401
            listing = await client.post("/mcp", json=CALL, headers={**MCP, **headers})
            assert listing.status_code == 401
        missing = await client.post("/mcp/no-such-notebook", json=CALL, headers={**MCP, **OWNER})
        assert missing.status_code == 404 and "notebook_not_found" in missing.text


async def test_database_errors_are_not_described_to_unverified_callers(db: Sandbox):
    marker = unreachable(db)
    db.registry.settings.connect_timeout = 3
    async with client_for(db) as client:
        responses: list[httpx.Response] = [
            await client.post("/mcp/offline", json=CALL, headers={**MCP, **BOGUS}),
            await client.post(
                "/v1/chat/completions",
                json={"model": "offline", "messages": [{"role": "user", "content": "hi"}]},
                headers=BOGUS,
            ),
            await client.get("/v1/models", headers=BOGUS),
        ]
        for response in responses:
            assert response.status_code == 401, response.text
            text = response.text
            assert marker not in text and "127.0.0.1" not in text and "INTERNAL_USER" not in text
            assert "DPY-" not in text and "ORA-" not in text
        owner = await client.post("/mcp/offline", json=CALL, headers={**MCP, **OWNER})
        assert owner.status_code == 503 and owner.headers["retry-after"]
        assert "glm db check offline" in owner.text
        models = (await client.get("/v1/models", headers=OWNER)).json()["data"]
        offline = next(m for m in models if m["id"] == "offline")
        assert offline["glm_available"] is False and offline["glm_state"] == "unreachable"


async def test_missing_or_malformed_credentials_do_no_database_work(db: Sandbox, monkeypatch):
    async with client_for(db) as client:

        def forbidden(*args, **kwargs):
            pytest.fail("Unauthenticated request attempted database work")

        monkeypatch.setattr(db.registry, "probe", forbidden)
        monkeypatch.setattr(db.registry, "connection", forbidden)
        monkeypatch.setattr(db.registry, "entries", forbidden)
        for headers in ({}, BOGUS, {"Authorization": "Bearer "}):
            assert (await client.get("/v1/models", headers=headers)).status_code == 401
            for slug in ("test", "unknown"):
                response = await client.post(f"/mcp/{slug}", json=CALL, headers={**MCP, **headers})
                assert response.status_code == 401
                response = await client.post(
                    "/v1/chat/completions",
                    json={"model": slug, "messages": [{"role": "user", "content": "hi"}]},
                    headers=headers,
                )
                assert response.status_code == 401


async def test_unverifiable_token_never_probes_readiness(db: Sandbox, monkeypatch):
    async with client_for(db) as client:

        def forbidden(*args, **kwargs):
            pytest.fail("An unverified token triggered a readiness probe")

        monkeypatch.setattr(db.registry, "probe", forbidden)
        for slug in ("test", "unknown"):
            response = await client.post(
                f"/mcp/{slug}",
                json=CALL,
                headers={**MCP, "Authorization": "Bearer " + "x" * 64},
            )
            assert response.status_code == 401


@pytest.mark.parametrize("scope", ["jobs", "tokens", "joplin"])
@pytest.mark.parametrize("state", ["ready", "needs_migration"])
async def test_named_mcp_requires_read_or_write_before_readiness(
    db: Sandbox, scope: str, state: str, monkeypatch
):
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="limited", scopes=[scope]))
        if state == "needs_migration":
            await execute(
                conn,
                "update schema_migrations set checksum='unapplied' "
                "where version=(select max(version) from schema_migrations)",
            )
    if state == "needs_migration":
        db.registry.invalidate(db.slug)

    probes = 0
    probe = db.registry.probe

    async def count_probe(*args, **kwargs):
        nonlocal probes
        probes += 1
        return await probe(*args, **kwargs)

    monkeypatch.setattr(db.registry, "probe", count_probe)
    async with client_for(db) as client:
        response = await client.post(
            "/mcp/test",
            json=CALL,
            headers={**MCP, "Authorization": f"Bearer {token.token}"},
        )
    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert "retry-after" not in response.headers
    assert probes == 0
