"""Pin the supported Streamable HTTP versions and the one permitted trace field."""

import json

import httpx
from test_mcp import external as external

from glm.db.sql import rows

META_TRACE = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
HEADER_TRACE = META_TRACE.replace("a", "1")


async def test_protocol_versions(external):
    db, _, url, reader, _, _ = external
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {reader.token}",
        "MCP-Protocol-Version": "2026-07-28",
    }
    async with httpx.AsyncClient(base_url=url, headers=headers) as client:
        for path in ("/mcp/test", "/mcp"):
            response = await client.post(
                path, json={"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
            )
            assert response.status_code == 400
            assert response.json() == {
                "jsonrpc": "2.0",
                "id": "server-error",
                "error": {
                    "code": -32600,
                    "message": (
                        "Bad Request: Unsupported protocol version: 2026-07-28. "
                        "Supported versions: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25"
                    ),
                },
            }
    async with db.connection() as conn:
        assert not await rows(conn, "select * from read_audit")


async def test_trace_context(external):
    db, _, url, reader, _, sid = external
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {reader.token}",
        "MCP-Protocol-Version": "2025-11-25",
        "traceparent": HEADER_TRACE,
    }
    invalid = [
        None,
        {},
        META_TRACE.upper(),
        META_TRACE + "\n",
        "ff" + META_TRACE[2:],
        META_TRACE.replace("a", "0"),
        META_TRACE.replace("b", "0"),
    ]
    async with httpx.AsyncClient(base_url=url, headers=headers) as client:
        for extra in [{"traceparent": META_TRACE}, {}, *({"traceparent": v} for v in invalid)]:
            meta = {
                **extra,
                "progressToken": "progress-secret",
                "future": {"nested": "unknown-secret"},
            }
            response = await client.post(
                "/mcp/test",
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "get_source",
                        "arguments": {"source_id": sid},
                        "_meta": meta,
                    },
                },
            )
            assert response.status_code == 200
            result = json.loads(response.text.split("data: ")[1].splitlines()[0])["result"]
            assert not result["isError"] and result["structuredContent"]["id"] == sid
            assert "secret" not in response.text and META_TRACE not in response.text
    async with db.connection() as conn:
        records = await rows(conn, "select * from read_audit order by created_at")
    assert [r["traceparent"] for r in records] == [META_TRACE, HEADER_TRACE] + [None] * len(invalid)
    assert all(r["protocol_version"] == "2025-11-25" for r in records)
    assert "secret" not in str(records)
