"""Stable reads preserve their source identity and evidence provenance."""

import hashlib

import pytest
from test_mcp import TEXT, content, http_session, text_of
from test_mcp import external as external

from glm.db.sql import transaction
from glm.ingest.service import edit, reprocess
from glm.jobs.worker import Worker


@pytest.mark.parametrize("by_id", [False, True])
async def test_passage_read_preserves_source_metadata(external, by_id):
    _, _, url, reader, _, _ = external
    async with http_session(url + "/mcp/test", reader.token) as session:
        found = content(
            await session.call_tool("search", {"query": "太陽能板", "include_derived": True})
        )["passages"]
        for passage in found:
            handle = {
                "source_id": passage["source_id"],
                "version": passage["version"],
                "start": passage["char_start"],
                "end": passage["char_end"],
            }
            result = await session.call_tool(
                "read_passage", {"chunk_id": passage["chunk_id"]} if by_id else handle
            )
            value = content(result)
            page = content(
                await session.call_tool("read_source", {"source_id": passage["source_id"]})
            )
            digest = hashlib.sha256(page["text"].encode()).hexdigest()
            assert (
                page["content_sha256"]
                == value["content_sha256"]
                == passage["content_sha256"]
                == digest
            )
            returned = value["passages"][0]
            assert returned["content_sha256"] == digest
            assert returned["provenance"] == passage["provenance"]
            assert returned["source_title"] == passage["source_title"]
            assert passage["source_title"] in text_of(result)
            assert ("DERIVED" in text_of(result)) == (passage["provenance"] == "derived")
            assert " ".join(f"{key}={val}" for key, val in handle.items()) in text_of(result)


async def test_stable_passage_survives_reprocessing(external):
    db, _, url, reader, _, source_id = external
    async with http_session(url + "/mcp/test", reader.token) as session:
        old = content(
            await session.call_tool("search", {"query": "太陽能板", "source_ids": [source_id]})
        )["passages"][0]
        start = old["text"].index("😀") + old["char_start"]
        handle = {
            "source_id": source_id,
            "version": old["version"],
            "start": start,
            "end": start + 2,
        }
        assert content(await session.call_tool("read_passage", handle))["text"] == "😀𠮷"
        async with db.connection() as conn, transaction(conn):
            await reprocess(conn, source_id)
        worker = Worker(db.registry)
        await worker.tick()
        await worker.drain()
        result = content(await session.call_tool("read_passage", handle))
        assert result["text"] == "😀𠮷" and result["version"] == old["version"]
        assert all(p["chunk_id"] != old["chunk_id"] for p in result["passages"])
        assert (await session.call_tool("read_passage", {"chunk_id": old["chunk_id"]})).isError


async def test_passage_rejects_ranges_beyond_the_source(external):
    _, _, url, reader, _, source_id = external
    async with http_session(url + "/mcp/test", reader.token) as session:
        page = content(await session.call_tool("read_source", {"source_id": source_id}))
        for end in (page["total_chars"] + 1, 50_001):
            result = await session.call_tool(
                "read_passage",
                {
                    "source_id": source_id,
                    "version": page["version"],
                    "start": 0,
                    "end": end,
                },
            )
            assert result.isError and "invalid_request" in text_of(result)


async def test_stable_passage_survives_superseding_version(external):
    db, _, url, reader, _, source_id = external
    async with http_session(url + "/mcp/test", reader.token) as session:
        page = content(await session.call_tool("read_source", {"source_id": source_id}))
        start = page["text"].index("😀")
        handle = {
            "source_id": source_id,
            "version": page["version"],
            "start": start,
            "end": start + 2,
        }
        async with db.connection() as conn, transaction(conn):
            await edit(conn, source_id, "更新後的原始筆記。Updated source text.", None, None)
        worker = Worker(db.registry)
        await worker.tick()
        await worker.drain()
        current = content(await session.call_tool("read_source", {"source_id": source_id}))
        assert current["version"] == page["version"] + 1
        result = await session.call_tool("read_passage", handle)
        value = content(result)
        assert value["text"] == "😀𠮷" and value["passages"] == []
        old = content(
            await session.call_tool(
                "read_source", {"source_id": source_id, "version": 1, "limit": 1}
            )
        )
        assert (
            old["content_sha256"]
            == value["content_sha256"]
            == hashlib.sha256(TEXT.encode()).hexdigest()
        )
        assert current["content_sha256"] != old["content_sha256"]
        assert value["provenance"] == "original"
        assert " ".join(f"{key}={val}" for key, val in handle.items()) in text_of(result)
        assert "Passages containing it:" not in text_of(result)
