"""Every transport rejects publisher credentials before notebook work."""

import base64
import re

import httpx
import pytest
from conftest import Sandbox
from fastapi import FastAPI
from mcp import types
from test_api_exposure import client_for

from glm.answer.service import Answers
from glm.api.errors import APIError
from glm.api.publisher_gate import publisher_path
from glm.db.sql import rows, transaction
from glm.dto import TokenCreate
from glm.mcp.auth import LOCAL, Access
from glm.mcp.server import create_server
from glm.mcp.tools import DEFINITIONS, Tools
from glm.store import browser, tokens


async def issue(db: Sandbox):
    async with db.connection() as conn, transaction(conn):
        return await tokens.create(
            conn, TokenCreate(name="publisher", scopes=["ingest"], producer="curator")
        )


def routes(app, prefix=""):
    for route in app.routes:
        path = prefix + getattr(route, "path", "")
        if hasattr(route, "original_router"):
            yield from routes(route.original_router, prefix + route.include_context.prefix)
        elif hasattr(route, "routes"):
            yield from routes(route, path)
        else:
            for method in getattr(route, "methods", ()) or ():
                yield (
                    method,
                    re.sub(
                        r"\{([^}:]+)(?::[^}]+)?\}",
                        lambda m: "test" if m[1] == "nb" else "01K00000000000000000000000",
                        path,
                    ),
                )


async def test_route_walk_and_future_route(db: Sandbox, monkeypatch):
    monkeypatch.setenv("GLM_CTX_PREVIEW", "false")
    issued = await issue(db)
    async with client_for(db) as client:
        assert isinstance(client._transport, httpx.ASGITransport)
        app = client._transport.app
        assert isinstance(app, FastAPI)

        async def forgotten():
            pytest.fail("A route without authentication accepted an ingest credential")

        app.add_api_route("/future-forgotten", forgotten, methods=["GET", "POST"])

        def forbidden(*args, **kwargs):
            pytest.fail("Restricted request reached notebook lookup")

        monkeypatch.setattr(db.registry, "entries", forbidden)
        monkeypatch.setattr(db.registry, "connection", forbidden)
        monkeypatch.setattr(db.registry, "probe", forbidden)
        visited = set(routes(app))
        assert len(visited) > 100
        print(f"Publisher gate: {len(visited)} route/method pairs")
        for method, path in sorted(visited):
            if publisher_path(method, path):
                continue
            response = await client.request(
                method,
                path,
                headers={"Authorization": "Bearer " + issued.token},
                content=b"not even valid JSON",
            )
            if method == "GET" and path in {"/health", "/api/v1/health"}:
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}
            elif path.startswith("/ctx/"):
                assert response.status_code == 404
                assert response.content == (b"" if method == "HEAD" else b"# Not found\n")
                assert response.headers["content-type"].startswith("text/markdown")
            else:
                assert response.status_code == 403, (method, path, response.text)
        monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
        for method in ("GET", "HEAD"):
            response = await client.request(
                method, "/ctx/p.md", headers={"Authorization": "Bearer " + issued.token}
            )
            assert response.status_code == 403
        # The gate runs even in local-development mode.
        db.registry.settings.auth_disabled = True
        assert (
            await client.get(
                "/future-forgotten",
                headers={
                    "Authorization": "Bearer " + issued.token,
                },
            )
        ).status_code == 403


async def test_browser_and_dav_refuse_before_discovery(db: Sandbox, monkeypatch):
    issued = await issue(db)
    async with db.connection() as conn:
        assert await browser.session_token(conn, issued.record.id) is None
    async with client_for(db) as client:

        def forbidden(*args, **kwargs):
            pytest.fail("Publisher sign-in attempted notebook discovery")

        monkeypatch.setattr(db.registry, "entries", forbidden)
        response = await client.post(
            "/api/v1/session",
            json={"token": issued.token},
            headers={"X-GLM-Browser": "1"},
        )
        assert response.status_code == 403, response.text
        assert "set-cookie" not in response.headers
        encoded = base64.b64encode(("curator:" + issued.token).encode()).decode()
        for path in ("/dav/test", "/dav/unknown"):
            response = await client.request(
                "PROPFIND",
                path,
                headers={
                    "Authorization": "Basic " + encoded,
                },
            )
            assert response.status_code == 403
        response = await client.get(
            "/health",
            headers=[
                ("Authorization", "Bearer " + issued.token),
                ("Authorization", "Bearer owner-test-token"),
            ],
        )
        assert response.status_code == 403


async def test_mcp_tool_walk(db: Sandbox):
    tools = Tools(Answers(db.registry), {"test": LOCAL})
    server = create_server(tools)
    listed = await server.request_handlers[types.ListToolsRequest](
        types.ListToolsRequest(method="tools/list")
    )
    assert isinstance(listed.root, types.ListToolsResult)
    names = {tool.name for tool in listed.root.tools}
    assert names == {*DEFINITIONS, "list_notebooks", "search_notebooks", "ask_notebooks"}
    tools.access = {"test": Access("token:publisher", "curator", frozenset({"ingest"}))}
    for name in names:
        result = await server.request_handlers[types.CallToolRequest](
            types.CallToolRequest(
                method="tools/call", params=types.CallToolRequestParams(name=name, arguments={})
            )
        )
        assert isinstance(result.root, types.CallToolResult)
        assert result.root.isError, name
        assert result.root.structuredContent is not None
        assert result.root.structuredContent["error"] == "insufficient_scope", name
    with pytest.raises(APIError):
        create_server(tools)  # Blocks future resources/prompts/tools at the server boundary.

    async def progress(message):
        pytest.fail("An ingest caller received MCP progress")

    with pytest.raises(APIError):
        await tools.call("future_undeclared_tool", "test", {}, "test", progress)
    async with db.connection() as conn:
        assert not await rows(conn, "select id from read_audit")
