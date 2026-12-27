"""Partial writes must leave the entire native JSON value readable by the thin driver."""

import pytest
from conftest import present

from glm.db.sql import Connection, execute, one
from glm.dto import JsonObject, SourceCreate, new_id
from glm.store import blobs, chat, joplin, mcp, pages, sources


def nested() -> JsonObject:
    return {
        "model": {"name": "研究", "optional": None, "value": "字" * 2000},
        "hits": [{"rank": 1}, {"rank": 2}],
    }


async def test_page_trace_patch(conn: Connection) -> None:
    thread = await chat.create_thread(conn, "Page")
    message = new_id()
    await execute(
        conn,
        """insert into messages(id,thread_id,role,status)
        values(:id,:thread,'assistant','completed')""",
        {"id": message, "thread": thread.id},
    )
    trace = {**nested(), "format_requested": None, "page_corrections": [{"block": "body"}]}
    await chat.save_trace(conn, message, trace)
    corrections = [{"block": "intro"}]
    await pages.save_page_trace(conn, message, "page", corrections)
    assert await chat.get_trace(conn, message) == {
        **trace,
        "format_requested": "page",
        "page_corrections": corrections,
    }


async def test_joplin_clear_ocr(conn: Connection) -> None:
    metadata = {**nested(), "extraction": {"by": "joplin"}, "joplin_ocr_resource_id": "abc"}
    source = await sources.create(conn, SourceCreate(kind="text", metadata=metadata))
    await joplin.clear_ocr_extraction(conn, source.id)
    assert present(await sources.get(conn, source.id)).metadata == nested()


@pytest.mark.parametrize("text", ["same", "changed"])
async def test_source_checked_hash(conn: Connection, text: str) -> None:
    metadata = {**nested(), "last_checked_sha256": "b" * 64}
    source = await sources.create(conn, SourceCreate(kind="text", metadata=metadata))
    await sources.add_version(conn, source.id, "same", [])
    raw = await blobs.put(conn, text.encode())
    result = await sources.add_version(conn, source.id, text, [], raw_sha256=raw.sha256)
    assert result.changed == (text == "changed")
    assert present(await sources.get(conn, source.id)).metadata == {
        **metadata,
        "last_checked_sha256": raw.sha256,
    }


async def test_source_patches_with_small_nested_metadata(conn: Connection) -> None:
    # Read the native column after each write, including adding and growing the hash.
    for previous in ({}, {"last_checked_sha256": None}, {"last_checked_sha256": "old"}):
        kept = {"model": {"optional": None, "tags": ["中文", "en"]}}
        metadata = {**kept, **previous, "extraction": {"by": "joplin", "details": {"n": 1}}}
        source = await sources.create(conn, SourceCreate(kind="text", metadata=metadata))
        await sources.add_version(conn, source.id, "same", [])
        for text in ("same", "changed"):
            raw = await blobs.put(conn, text.encode())
            await sources.add_version(conn, source.id, text, [], raw_sha256=raw.sha256)
            metadata["last_checked_sha256"] = raw.sha256
            assert present(await sources.get(conn, source.id)).metadata == metadata
        await joplin.clear_ocr_extraction(conn, source.id)
        assert present(await sources.get(conn, source.id)).metadata == {
            **kept,
            "last_checked_sha256": metadata["last_checked_sha256"],
        }


async def test_message_patches_preserve_nested_arrays(conn: Connection) -> None:
    thread = await chat.create_thread(conn, "C1c")
    message = new_id()
    metadata = {**nested(), "provenance": None, "error": {"code": "old", "detail": None}}
    await execute(
        conn,
        """insert into messages(id,thread_id,role,status,metadata)
        values(:id,:thread,'assistant','streaming',:metadata)""",
        {"id": message, "thread": thread.id, "metadata": metadata},
    )

    async def read() -> JsonObject:
        row = await one(conn, "select metadata from messages where id=:id", {"id": message})
        return present(row)["metadata"]

    await mcp.mark_derived(conn, message)
    expected = {**metadata, "provenance": "derived"}
    assert await read() == expected

    assert await chat.recover_interrupted(conn, thread_id=thread.id, max_age_seconds=0) == 1
    assert await read() == {
        **expected,
        "error": {
            "code": "interrupted",
            "detail": "This answer was interrupted before it could finish. Please try again.",
        },
    }
