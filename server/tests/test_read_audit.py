"""Read receipts through the official client, including real Oracle write failures."""

import asyncio
import base64
import json
import os
import sys
from collections import Counter

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl, ValidationError
from test_answer_disconnect import listening
from test_answers import thread
from test_api_exposure import OWNER, client_for
from test_federated_search import three_search_notebooks as three_search_notebooks
from test_mcp import content, http_session
from test_mcp import external as external
from typer.testing import CliRunner

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.cli.main import app
from glm.db.sql import execute, rows, transaction
from glm.dto import SourceCreate
from glm.mcp.auth import LOCAL, Access
from glm.mcp.server import create_server
from glm.mcp.settings import MCPSettings
from glm.mcp.tools import Tools
from glm.store import sources


async def test_read_operations_and_scope(external):
    db, _, url, reader, writer, sid = external
    async with httpx.AsyncClient() as client:
        assert (await client.post(url + "/mcp/test")).status_code == 401
    async with http_session(url + "/mcp/test", reader.token) as session:
        await session.list_tools()
        await session.list_resource_templates()
        await session.list_prompts()
        saved = {"thread_id": await thread(db), "question": "太陽能板"}
        assert (await session.call_tool("ask", saved)).isError
        expected = []
        for name, args in [
            ("get_source", {"source_id": sid}),
            ("source_status", {"source_id": sid}),
            ("read_source", {"source_id": sid}),
            ("read_passage", {"source_id": sid, "version": 1, "start": 0, "end": 2}),
            ("search", {"query": "太陽能板"}),
            ("ask", {"question": "太陽能板"}),
            ("list_sources", {"limit": 2}),
            ("notebook_info", {}),
        ]:
            value = content(await session.call_tool(name, args))
            if name == "ask":
                expected.append({c["source_id"] for c in value["citations"]})
            elif name == "list_sources":
                expected.append({c["id"] for c in value["items"]})
            else:
                expected.append(set() if name == "notebook_info" else {sid})
        await session.read_resource(AnyUrl(f"glm://test/sources/{sid}"))
        await session.get_prompt("answer", {"question": "private"})
        assert (await session.call_tool("get_source", {"source_id": "private"})).isError
        assert (await session.call_tool("search", {"query": ""})).isError
    async with http_session(url + "/mcp/test", writer.token) as session:
        answer = content(await session.call_tool("ask", saved))
        expected.extend([{sid}, set(), set(), set(), {c["source_id"] for c in answer["citations"]}])
    async with db.connection() as conn:
        records = await rows(conn, "select * from read_audit order by created_at")
    assert Counter(r["operation"] for r in records) == {
        "get_source": 2,
        "source_status": 1,
        "read_source": 1,
        "read_passage": 1,
        "search": 2,
        "ask": 2,
        "list_sources": 1,
        "notebook_info": 1,
        "resources/read": 1,
        "prompts/get": 1,
    }
    assert [r["outcome"] for r in records] == ["ok"] * 10 + ["not_found", "invalid_request", "ok"]
    for i, row in enumerate(records):
        identity = writer.record if i == 12 else reader.record
        assert row["token_name"] == identity.name and row["token_id"] == identity.id
        assert row["principal"] == "token" and row["surface"] == "mcp_named"
        assert row["client_name_unverified"] == "SDK integration"
        assert row["source_count"] == len(row["source_ids"])
        assert "private" not in str(row) and "太陽能板" not in str(row)
        assert set(row["source_ids"]) == expected[i]


async def test_global_audit(three_search_notebooks):
    db, _, ids = three_search_notebooks
    async with client_for(db) as client:
        res = await client.post(
            "/api/v1/agent-tokens",
            headers=OWNER,
            json={
                "name": "pair",
                "grants": [{"notebook": s, "scopes": ["read"]} for s in ("test", "second")],
            },
        )

    async with listening(create_app(registry=db.registry)) as port:
        async with http_session(f"http://127.0.0.1:{port}/mcp", res.json()["token"]) as session:
            content(await session.call_tool("list_notebooks", {}))
            content(await session.call_tool("search_notebooks", {"query": "太陽能板"}))
            answer = content(await session.call_tool("ask_notebooks", {"question": "太陽能板"}))
            content(
                await session.call_tool(
                    "search_notebooks", {"query": "太陽能板", "notebooks": ["second"]}
                )
            )
        for slug in ("test", "second", "third"):
            async with db.registry.connection(slug) as conn:
                records = await rows(conn, "select * from read_audit order by created_at")
            if slug == "third":
                assert not records
                continue
            assert [r["operation"] for r in records] == [
                "list_notebooks",
                "search_notebooks",
                "ask_notebooks",
            ] + (["search_notebooks"] if slug == "second" else [])
            assert all(r["surface"] == "mcp_global" and r["token_name"] == "pair" for r in records)
            assert records[0]["source_ids"] == [] and records[1]["source_ids"] == [ids[slug]]
            assert set(records[2]["source_ids"]) == {
                c["source_id"] for c in answer["citations"] if c["notebook"] == slug
            }


async def refuse_audit(db, slug="test"):
    async with db.registry.connection(slug) as conn:
        await execute(
            conn,
            """create trigger refuse_audit before insert on read_audit
            begin raise_application_error(-20010,'private'); end;""",
        )


async def test_failure_closed(external):
    db, _, url, reader, _, sid = external
    await refuse_audit(db)
    async with http_session(url + "/mcp/test", reader.token) as session:
        for key in (sid, "unknown"):
            result = await session.call_tool("read_source", {"source_id": key})
            assert result.isError and result.structuredContent == {
                "error": "operation_failed",
                "detail": "An internal error occurred",
            }
            assert sid not in result.model_dump_json() and "private" not in result.model_dump_json()


async def test_retention_cap_and_cli(db, monkeypatch):
    assert MCPSettings().read_audit_days == 30
    for invalid in (0, 366):
        monkeypatch.setenv("GLM_READ_AUDIT_DAYS", str(invalid))
        with pytest.raises(ValidationError):
            MCPSettings()
    monkeypatch.setenv("GLM_READ_AUDIT_DAYS", "2")
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            """insert into read_audit
          (id, created_at, principal, surface, operation, source_ids, source_count, outcome)
          select lpad(level,26,'0'),systimestamp - interval '3' day,'owner','mcp_stdio',
          'search',json('[]'),0,'ok' from dual connect by level<=103""",
        )
        for i in range(55):
            await sources.create(conn, SourceCreate(kind="text", title=str(i)))
    server = create_server(Tools(Answers(db.registry), {"test": LOCAL}, stdio=True), "test")
    async with create_connected_server_and_client_session(server) as session:
        listed = content(await session.call_tool("list_sources", {"limit": 100}))
    async with db.connection() as conn:
        records = await rows(conn, "select * from read_audit order by created_at desc")
    assert len(records) == 4
    entry = records[0]
    assert entry["source_ids"] == [s["id"] for s in listed["items"][:50]]
    assert entry["source_count"] == 55 and entry["principal"] == "owner"
    assert entry["token_name"] is entry["token_id"] is None
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))

    async def cli(*args):
        res = await asyncio.to_thread(CliRunner().invoke, app, ["audit", "reads", "test", *args])
        assert res.exit_code == 0, res.exception
        return res.stdout

    assert len(json.loads(await cli("--limit", "2", "--json"))) == 2
    assert json.loads(await cli("--token", "absent", "--json")) == []
    assert [
        r["id"]
        for r in json.loads(await cli("--since", entry["created_at"].date().isoformat(), "--json"))
    ] == [entry["id"]]
    assert "list_sources" in await cli("--limit", "1")


async def test_global_read_after_probe_timeout(three_search_notebooks, monkeypatch, subtests):
    db, _, ids = three_search_notebooks
    async with client_for(db) as client:

        async def grant(name, slugs):
            response = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={"name": name, "grants": [{"notebook": s, "scopes": ["read"]} for s in slugs]},
            )
            return response.json()["token"]

        single = await grant("single", ["test"])
        pair = await grant("pair", ["test", "second"])

    # The survey verifies the grant but caches a single readiness timeout.
    # The federated search immediately rechecks readiness against the live database.
    probe = db.registry.probe
    timed_out = False

    async def timeout_once(slug, **kwargs):
        nonlocal timed_out
        if slug == "test" and not timed_out:
            timed_out = True
            raise TimeoutError
        return await probe(slug, **kwargs)

    monkeypatch.setenv("GLM_MCP_UNREACHABLE_SECONDS", "120")
    calls = (
        ("search_notebooks", {"query": "太陽能板"}),
        ("ask_notebooks", {"question": "太陽能板"}),
    )
    async with listening(create_app(registry=db.registry)) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with http_session(url, single) as session:
            monkeypatch.setattr(db.registry, "probe", timeout_once)
            listed = content(await session.call_tool("list_notebooks", {}))
            assert listed["notebooks"][0]["state"] == "unreachable"
            await refuse_audit(db)
            try:
                for name, args in calls:
                    result = await session.call_tool(name, args)
                    with subtests.test(refused=name):
                        assert result.isError
                        assert result.structuredContent == {
                            "error": "operation_failed",
                            "detail": "An internal error occurred",
                        }
                        assert ids["test"] not in result.model_dump_json()
            finally:
                async with db.connection() as conn:
                    await execute(conn, "drop trigger refuse_audit")
            assert timed_out
            for name, args in calls:
                value = content(await session.call_tool(name, args))
                assert ids["test"] in str(value)
            async with db.connection() as conn:
                records = await rows(conn, "select * from read_audit order by created_at")
            with subtests.test(grant="single"):
                assert [r["operation"] for r in records] == [name for name, _ in calls]
                assert all(
                    r["source_ids"] == [ids["test"]] and r["token_name"] == "single"
                    for r in records
                )
        async with http_session(url, pair) as session:
            result = await session.call_tool(*calls[0])
            with subtests.test(grant="pair"):
                assert {i["notebook"] for i in content(result)["items"]} == {"test", "second"}
                for slug in ("test", "second"):
                    async with db.registry.connection(slug) as conn:
                        [row] = await rows(conn, "select * from read_audit where token_name='pair'")
                    assert row["source_ids"] == [ids[slug]] and row["outcome"] == "ok"


async def test_owner_ask_registry_audit(three_search_notebooks):
    db, _, ids = three_search_notebooks
    # Owner research can search registry notebooks beyond the initial access map.
    owner = Access("user:owner", "owner", LOCAL.scopes)
    server = create_server(Tools(Answers(db.registry), {"second": owner}))
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("ask_notebooks", {"question": "太陽能板"})
    answer = content(result)
    for slug in ("test", "second", "third"):
        async with db.registry.connection(slug) as conn:
            [row] = await rows(conn, "select * from read_audit")
        assert row["principal"] == "owner" and row["operation"] == "ask_notebooks"
        cited = any(c["notebook"] == slug for c in answer["citations"])
        assert row["source_ids"] == ([ids[slug]] if cited else [])


async def test_global_stdio_readiness(three_search_notebooks, monkeypatch):
    db, _, _ = three_search_notebooks
    async with db.registry.connection("third") as conn, transaction(conn):
        await execute(conn, "update schema_migrations set checksum='pending' where version=1")
    await refuse_audit(db, "third")
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from glm.cli.main import app; app()", "mcp", "--read-only"],
        env={k: v for k, v in os.environ.items() if k.startswith("GLM_")},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("list_notebooks", {})
    listing = content(result)["notebooks"]
    assert [(item["slug"], item["state"]) for item in listing] == [
        ("second", "ready"),
        ("test", "ready"),
        ("third", "needs_migration"),
    ]
    assert "glm db migrate third" in listing[-1]["reason"]
    for item in listing[:2]:
        assert item["scopes"] == ["read"]
        async with db.registry.connection(item["slug"]) as conn:
            [row] = await rows(conn, "select * from read_audit")
        assert row["surface"] == "mcp_stdio" and row["operation"] == "list_notebooks"


async def test_list_resources_errors(external, subtests):
    db, _, url, reader, _, _ = external
    await refuse_audit(db)
    async with http_session(url + "/mcp/test", reader.token) as session:
        with pytest.raises(McpError) as refused:
            await session.list_resources()
        with subtests.test(audit=True):
            assert refused.value.error.code == -32603
            assert refused.value.error.data == {
                "error": "operation_failed",
                "detail": "An internal error occurred",
            }
        for cursor in ("bad", base64.urlsafe_b64encode(b'["test","bad"]').decode()):
            with pytest.raises(McpError) as invalid:
                await session.list_resources(cursor=cursor)
            with subtests.test(cursor=cursor):
                assert invalid.value.error.data == {
                    "error": "invalid_request",
                    "detail": "Invalid tool request / 工具請求無效",
                }


@pytest.mark.parametrize("named", [False, True])
async def test_local_session_tracks_notebook_readiness(three_search_notebooks, named):
    """An open client must stop reading during migration and resume afterwards."""
    db, _, ids = three_search_notebooks
    access = Access(LOCAL.actor, LOCAL.name, frozenset({"read"}))
    grants = {db.slug: access} if named else {s: access for s in ("test", "second", "third")}
    server = create_server(
        Tools(Answers(db.registry), grants, stdio=True),
        db.slug if named else None,
    )
    target = {} if named else {"notebook": db.slug}
    async with create_connected_server_and_client_session(server) as session:
        assert not (await session.call_tool("list_sources", target)).isError
        async with db.connection() as conn, transaction(conn):
            [saved] = await rows(conn, "select checksum from schema_migrations where version=1")
            await execute(conn, "update schema_migrations set checksum='pending' where version=1")
        try:
            target_result = await session.call_tool("list_sources", target)
            assert target_result.isError and target_result.structuredContent
            assert target_result.structuredContent["error"] == "notebook_needs_migration"
            with pytest.raises(McpError) as prompt:
                await session.get_prompt("answer", {**target, "question": "Research notes"})
            assert (
                prompt.value.error.data
                and prompt.value.error.data["error"] == "notebook_needs_migration"
            )
            with pytest.raises(McpError) as resource:
                await session.read_resource(AnyUrl(f"glm://test/sources/{ids['test']}"))
            assert (
                resource.value.error.data
                and resource.value.error.data["error"] == "notebook_needs_migration"
            )
            listing = await session.list_resources()
            expected = set() if named else {"second", "third"}
            assert {item.uri.host for item in listing.resources} == expected
            async with db.connection() as conn:
                [row] = await rows(conn, "select operation from read_audit")
                assert row["operation"] == "list_sources"
        finally:
            async with db.connection() as conn, transaction(conn):
                await execute(
                    conn, "update schema_migrations set checksum=:checksum where version=1", saved
                )
        assert not (await session.call_tool("list_sources", target)).isError
        async with db.connection() as conn:
            assert len(await rows(conn, "select id from read_audit")) == 2
