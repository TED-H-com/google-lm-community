"""Inspect a bounded evidence chain or find a publisher's live source by key."""

import hashlib
from datetime import datetime

from conftest import Sandbox
from mcp.shared.memory import create_connected_server_and_client_session
from test_api_exposure import client_for
from test_mcp import content, text_of
from test_publish import BASE, body, credential, finish

from glm.answer.service import Answers
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.mcp.auth import LOCAL
from glm.mcp.server import create_server
from glm.mcp.tools import Tools
from glm.store import sources


def inspect_server(db: Sandbox):
    return create_server(Tools(Answers(db.registry), {"test": LOCAL}, stdio=True), "test")


async def test_chain_and_schema(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        s = await sources.create(conn, SourceCreate(kind="note", provenance="derived", title="log"))
        for i in range(1, 22):
            await sources.add_version(conn, s.id, f"😀第{i}版", [])
        await sources.set_approval(conn, s.id, 21, "user:owner", "owner")
    async with create_connected_server_and_client_session(inspect_server(db)) as session:
        result = await session.call_tool("get_source", {"source_id": s.id})
        data = content(result)
        assert data["current_version"] == 21 and data["versions_truncated"] is True
        versions = data["versions"]
        assert [v["version"] for v in versions] == list(range(21, 1, -1))
        for v in versions:
            i = v["version"]
            text = f"😀第{i}版"
            assert datetime.fromisoformat(v["created_at"]).tzinfo is not None
            digest = hashlib.sha256(text.encode()).hexdigest()
            assert v == {
                "version": i,
                "current": i == 21,
                "approved": i == 21,
                "created_at": v["created_at"],
                "content_sha256": digest,
                "chars": len(text),
            }
            assert sum(digest in line for line in text_of(result).splitlines()) == 1
        async with db.connection() as conn, transaction(conn):
            await sources.add_version(conn, s.id, "new", [])
        later = content(await session.call_tool("get_source", {"source_id": s.id}))
        assert not any(v["approved"] for v in later["versions"])
        tool = next(t for t in (await session.list_tools()).tools if t.name == "get_source")
        assert tool.inputSchema["oneOf"] and tool.outputSchema
        assert {"versions", "current_version", "versions_truncated", "publisher"} <= set(
            tool.outputSchema["properties"]
        )
        for invalid in (
            {},
            {"source_id": s.id, "doc_key": "key"},
            {"source_id": s.id, "producer": "one"},
        ):
            err = await session.call_tool("get_source", invalid)
            assert (
                err.isError
                and err.structuredContent
                and err.structuredContent["error"] == "invalid_request"
            )


async def test_key_ambiguity_and_retraction(db: Sandbox) -> None:
    first, other = await credential(db, "first"), await credential(db, "other")
    path = BASE + "/documents/note-1"
    async with (
        client_for(db) as client,
        create_connected_server_and_client_session(inspect_server(db)) as session,
    ):
        key = {"doc_key": "note-1"}
        receipt = (await client.put(path, headers=first, json=body())).json()["receipt"]
        pending = content(await session.call_tool("get_source", key))
        assert pending["current_version"] is None and pending["versions"] == []
        sid = await finish(db, receipt)
        by_key = content(await session.call_tool("get_source", key))
        assert by_key == content(await session.call_tool("get_source", {"source_id": sid}))
        assert not by_key["versions_truncated"] and len(by_key["versions"]) == 1
        assert by_key["publisher"] == {
            "producer": "first",
            "doc_key": "note-1",
            "control": "producer",
        }
        second = (await client.put(path, headers=other, json=body())).json()["receipt"]
        second_id = await finish(db, second)
        bad = await session.call_tool("get_source", key)
        assert bad.isError and bad.structuredContent == {
            "error": "ambiguous_doc_key",
            "detail": "doc_key matches documents of more than one producer; pass producer",
        }
        assert sid not in text_of(bad) and second_id not in text_of(bad)
        assert (
            content(await session.call_tool("get_source", {**key, "producer": "other"}))["id"]
            == second_id
        )
        assert (await client.delete(path + "?expected_version=1", headers=other)).status_code == 200
        assert content(await session.call_tool("get_source", key)) == by_key
