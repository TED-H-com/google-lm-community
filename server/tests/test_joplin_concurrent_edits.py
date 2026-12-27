"""Document the recovery limits of concurrent Joplin writes."""

import asyncio
from pathlib import Path
from uuid import uuid4

import httpx
from conftest import Sandbox, present
from joplin_support import NotebookAPI
from test_joplin import client as client
from test_joplin import drain, note, put
from test_joplin_integration import work

from glm.db.sql import rows
from glm.joplin.format import parse
from glm.store import joplin as store


async def test_stale_write_keeps_an_already_ingested_edit_as_a_source_version(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    db.registry.settings.lease_seconds = 60
    ident = uuid4().hex
    path = f"{ident}.md"
    await put(client, path, note(ident, "Original"))
    await drain(db)
    await work(db)
    first_read, stale_read = await asyncio.gather(
        client.get(f"/dav/test/{path}"), client.get(f"/dav/test/{path}")
    )
    assert first_read.content == stale_read.content

    assert (await put(client, path, note(ident, "Device A edit"))).status_code == 204
    await drain(db)
    await work(db)
    assert (await put(client, path, note(ident, "Device B edit"))).status_code == 204
    await drain(db)
    await work(db)

    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]
    api = NotebookAPI(client)
    versions = (await api.json("GET", f"/sources/{source_id}/versions"))["items"]
    assert [value["version"] for value in versions] == [3, 2, 1]
    previous = await api.json("GET", f"/sources/{source_id}/content", params={"version": 2})
    assert previous["text"] == "Device A edit"
    original = await api.request("GET", f"/sources/{source_id}/raw", params={"version": 2})
    assert original.status_code == 200
    assert original.content == b"Device A edit"
    assert parse((await client.get(f"/dav/test/{path}")).content).body == "Device B edit"


async def test_simultaneous_writes_may_keep_losing_edit_only_in_dav_history(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    db.registry.settings.lease_seconds = 60
    ident = uuid4().hex
    path = f"{ident}.md"
    await put(client, path, note(ident, "Original"))
    await drain(db)
    await work(db)
    first_read, second_read = await asyncio.gather(
        client.get(f"/dav/test/{path}"), client.get(f"/dav/test/{path}")
    )
    assert first_read.content == second_read.content
    results = await asyncio.gather(
        put(client, path, note(ident, "Device A edit")),
        put(client, path, note(ident, "Device B edit")),
    )
    assert [result.status_code for result in results] == [204, 204]
    winner = parse((await client.get(f"/dav/test/{path}")).content).body
    loser = ({"Device A edit", "Device B edit"} - {winner}).pop()
    await drain(db)
    await work(db)

    async with db.connection() as conn:
        source_id = present(await store.link(conn, ident))["source_id"]
        history = await rows(
            conn, "select data from joplin_history where path=:path order by seq", {"path": path}
        )
    assert [parse(row["data"]).body for row in history] == ["Original", loser]
    api = NotebookAPI(client)
    versions = (await api.json("GET", f"/sources/{source_id}/versions"))["items"]
    assert [value["version"] for value in versions] == [2, 1]
    assert (await api.json("GET", f"/sources/{source_id}/content"))["text"] == winner


def test_joplin_documents_concurrent_edit_recovery() -> None:
    doc = (Path(__file__).resolve().parents[2] / "docs/api/joplin.md").read_text()
    assert "## Concurrent edits / 同時編輯" in doc
    section = doc.split("## Concurrent edits / 同時編輯", 1)[1].split("\n## ", 1)[0]
    for required in (
        "last successful write",
        "/sources/{source_id}/versions",
        "/sources/{source_id}/content?version=",
        "joplin_history",
        "before projection or ingestion",
        "not guaranteed",
        "最後",
        "來源版本",
        "不保證",
    ):
        assert required in section
