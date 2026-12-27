"""MCP `ask` and streamed chat completions closed at every stage, over a real socket.

The model is a stand-in command-line runner (a real child process), as in
test_answer_disconnect.py: after the socket closes, the stored message is `cancelled`,
the runner process is gone, no pooled session is lost, and the next request works.
"""

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import oracledb
import pytest
from answer_data import seed
from conftest import Sandbox
from test_answer_disconnect import listening, observe_cleanup, standin, wait_stage

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.sql import execute, one, transaction
from glm.store import chat, retrieval


async def assistant_row(db: Sandbox):
    async with oracledb.connect_async(**db.config.connect_args()) as conn:
        return await one(
            conn,
            """select status,content,metadata from messages where role='assistant'
            order by id desc fetch first 1 rows only""",
        )


def mcp_request(port: int, thread_id: str) -> bytes:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ask",
                "arguments": {"question": "What is a notebook database?", "thread_id": thread_id},
                "_meta": {"progressToken": "p"},
            },
        }
    ).encode()
    return (
        f"POST /mcp/test HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n"
        "MCP-Protocol-Version: 2025-06-18\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


def completion_request(port: int) -> bytes:
    body = json.dumps(
        {
            "model": "test",
            "user": "disconnect",
            "stream": True,
            "messages": [{"role": "user", "content": "What is a notebook database?"}],
        }
    ).encode()
    return (
        f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


@pytest.mark.parametrize("transport", ["mcp", "openai"])
@pytest.mark.parametrize("stage", ["planning", "retrieval", "writing"])
async def test_external_disconnect_at_every_stage(
    db: Sandbox, tmp_path: Path, monkeypatch, stage: str, transport: str
):
    await seed(
        db.registry, db.slug, [("Notebook", "A notebook database keeps its sources together.")]
    )
    profiles, records = standin(tmp_path, stage, monkeypatch)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    cleanup = observe_cleanup(app.state.answers, monkeypatch)
    db.registry.settings.auth_disabled = True
    entered = asyncio.Event()
    original = retrieval.search

    async def delayed(conn, *args):
        if stage == "retrieval":
            entered.set()
            await execute(conn, "begin dbms_session.sleep(30); end;")
        return await original(conn, *args)

    monkeypatch.setattr(retrieval, "search", delayed)
    async with listening(app) as port:
        async with db.connection() as conn, transaction(conn):
            tid = (await chat.create_thread(conn)).id
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(mcp_request(port, tid) if transport == "mcp" else completion_request(port))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert b" 200 " in head.split(b"\r\n")[0], head
        await wait_stage(records, stage, entered)
        await asyncio.sleep(0.05)
        closed = time.perf_counter()
        writer.close()
        await writer.wait_closed()
        async with asyncio.timeout(6):
            await cleanup.wait()
            row = await assistant_row(db)
        elapsed = time.perf_counter() - closed
        print("EXTERNAL_DISCONNECT", transport, stage, f"{elapsed:.3f}s", flush=True)
        assert row and row["status"] == "cancelled", row
        assert row["metadata"]["provenance"] == "derived"
        assert row["metadata"]["evidence"] is None and row["metadata"]["gap"] is None
        if stage == "writing":
            assert row["content"].startswith("A notebook database keeps its sources together.")
        assert (await db.registry.pool(db.slug)).busy == 0
        for line in records.read_text().splitlines() if records.exists() else []:
            with pytest.raises(ProcessLookupError):
                os.kill(int(line.split(":")[1]), 0)
        async with httpx.AsyncClient(timeout=5) as client:
            normal = await client.get(f"http://127.0.0.1:{port}/api/v1/notebooks/test/sources")
            assert normal.status_code == 200, normal.text
            models = await client.get(f"http://127.0.0.1:{port}/v1/models")
            assert models.status_code == 200 and models.json()["data"]
