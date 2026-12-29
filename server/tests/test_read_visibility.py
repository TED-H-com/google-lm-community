"""Compare wire bytes for missing and invisible reads, with a fixed JSON-RPC id."""

import json
from collections import defaultdict
from typing import Any

import httpx
from test_answer_disconnect import listening
from test_federated_search import three_search_notebooks as three_search_notebooks
from test_mcp import http_session
from test_publish import BASE, body, credential, finish

from glm.api.app import create_app
from glm.db.sql import one, transaction
from glm.dto import TokenCreate, new_id
from glm.jobs.worker import Worker
from glm.store import chunks, joplin, sources, tokens


async def test_invisible_read_matrix(three_search_notebooks):
    db, _, ids = three_search_notebooks
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    publisher = await credential(db)
    headers = {
        "Authorization": f"Bearer {reader.token}",
        "Accept": "application/json, text/event-stream",
    }
    async with (
        listening(create_app(registry=db.registry)) as port,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers=headers,
        ) as client,
    ):
        async with http_session(f"http://127.0.0.1:{port}/mcp/test", reader.token) as session:
            prompt = await session.get_prompt("summarise_source", {"source_id": ids["test"]})
            assert ids["test"] in prompt.model_dump_json()
        async with db.connection() as conn:
            record = await one(
                conn, "select source_ids from read_audit where operation='prompts/get'"
            )
            assert record and record["source_ids"] == [ids["test"]]
        cases = [(new_id(), new_id(), "unknown")]
        for key in ("retracted", "deleted"):
            path = f"{BASE}/documents/{key}"
            res = await client.put(path, headers=publisher, json=body())
            sid = await finish(db, res.json()["receipt"])
            async with db.connection() as conn, transaction(conn):
                cid = (await chunks.list_version(conn, sid, 1))[0].id
                if key == "deleted":
                    await sources.soft_delete(conn, sid)
            if key == "retracted":
                assert (
                    await client.delete(path + "?expected_version=1", headers=publisher)
                ).status_code == 200
            cases.append((sid, cid, key))
        async with db.connection() as conn, transaction(conn):
            sid = ids["test"]
            cid = (await chunks.list_version(conn, sid, 1))[0].id
            await joplin.withdraw(conn, sid)
            cases.append((sid, cid, "withdrawn"))
        async with db.registry.connection("third") as conn, transaction(conn):
            other = await tokens.create(
                conn, TokenCreate(name="other", scopes=["ingest"], producer="curator")
            )
        hidden = BASE.replace("/test/", "/third/")
        receipt = await client.put(
            hidden + "/documents/private",
            headers={"Authorization": f"Bearer {other.token}"},
            json=body(),
        )
        worker = Worker(db.registry)
        await worker.tick()
        await worker.drain()

        async with db.registry.connection("third") as conn:
            row = await one(
                conn,
                "select source_id from publish_receipts where id=:id",
                {"id": receipt.json()["receipt"]},
            )
            assert row
            sid = row["source_id"]
            cid = (await chunks.list_version(conn, sid, 1))[0].id
            cases.append((sid, cid, "private"))

        errors: dict[str, set[tuple[int, bytes]]] = defaultdict(set)

        async def rpc(endpoint: str, method: str, params: dict[str, Any]) -> None:
            res = await client.post(
                endpoint, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )
            data = next(line[6:] for line in res.content.splitlines() if line.startswith(b"data: "))
            errors["tool" if method == "tools/call" else "rpc"].add((res.status_code, data))

        for sid, cid, key in cases:
            for suffix in (
                "",
                "/versions",
                "/content",
                "/raw",
                "/chunks",
                "/guide",
                "/guide?version=1",
            ):
                res = await client.get(f"/api/v1/notebooks/test/sources/{sid}{suffix}")
                errors["rest"].add((res.status_code, res.content))
            res = await client.get(f"/api/v1/notebooks/test/chunks/{cid}")
            errors["rest"].add((res.status_code, res.content))
            for endpoint, slug in [("/mcp/test", "test"), ("/mcp", "test")]:
                nb = {"notebook": slug} if endpoint == "/mcp" else {}
                for name, args in [
                    ("get_source", {"source_id": sid}),
                    ("get_source", {"doc_key": key}),
                    ("get_source", {"doc_key": key, "producer": "curator"}),
                    ("source_status", {"source_id": sid}),
                    ("read_source", {"source_id": sid}),
                    ("read_passage", {"source_id": sid, "version": 1, "start": 0, "end": 1}),
                    ("read_passage", {"chunk_id": cid}),
                ]:
                    await rpc(endpoint, "tools/call", {"name": name, "arguments": {**nb, **args}})
                await rpc(
                    endpoint,
                    "prompts/get",
                    {"name": "summarise_source", "arguments": {**nb, "source_id": sid}},
                )
                for path in (f"sources/{sid}", f"passages/{cid}", f"passages/{sid}/1/0-1"):
                    await rpc(endpoint, "resources/read", {"uri": f"glm://{slug}/{path}"})
        for slug in ("unknown", "third"):
            for name, args in [
                ("get_source", {"source_id": sid}),
                ("search", {"query": "q"}),
                ("notebook_info", {}),
            ]:
                await rpc(
                    "/mcp", "tools/call", {"name": name, "arguments": {"notebook": slug, **args}}
                )
            await rpc(
                "/mcp",
                "prompts/get",
                {"name": "summarise_source", "arguments": {"notebook": slug, "source_id": sid}},
            )
            await rpc("/mcp", "resources/read", {"uri": f"glm://{slug}/sources/{sid}"})
        assert {kind: len(bodies) for kind, bodies in errors.items()} == {
            "rest": 1,
            "tool": 1,
            "rpc": 1,
        }
        status, data = errors["rest"].pop()
        problem = json.loads(data)
        assert status == 404 and problem["code"] == "not_found"
        expected = {"error": problem["code"], "detail": problem["detail"]}
        status, data = errors["tool"].pop()
        tool = json.loads(data)["result"]
        assert status == 200 and tool["isError"] and tool["structuredContent"] == expected
        status, data = errors["rpc"].pop()
        assert status == 200 and json.loads(data)["error"]["data"] == expected
