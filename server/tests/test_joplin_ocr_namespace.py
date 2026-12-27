"""Joplin client IDs must not alias the gateway's OCR transcripts."""

from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest
from conftest import Sandbox, present
from test_joplin import client as client
from test_joplin import drain, note, put

from glm.db import migrations
from glm.db.sql import execute, transaction
from glm.dto import SourceCreate
from glm.joplin.format import Item, serialize
from glm.joplin.projection import Graph, ocr_id, project
from glm.store import joplin as store
from glm.store import sources


@pytest.mark.parametrize("first", ["note", "ocr"])
async def test_client_id_cannot_replace_ocr_transcript(
    client: httpx.AsyncClient, db: Sandbox, first: str
) -> None:
    resource_id = uuid4().hex
    client_id = uuid5(NAMESPACE_URL, f"joplin:ocr:{resource_id}").hex
    original = note(client_id, "Original client text", title="Client note")

    async def add_note() -> None:
        await put(client, f"{client_id}.md", original)
        await drain(db)

    async def add_resource() -> None:
        await put(client, f".resource/{resource_id}", b"%PDF scanner image")
        await put(
            client,
            f"{resource_id}.md",
            serialize(resource_id, 4, "Scan", mime="application/pdf", ocr_text="OCR transcript"),
        )
        await drain(db)

    if first == "note":
        await add_note()
    else:
        await add_resource()
    async with db.connection() as conn:
        first_id = client_id if first == "note" else ocr_id(resource_id)
        first_source = present(await store.link(conn, first_id))["source_id"]

    if first == "note":
        await add_resource()
    else:
        await add_note()

    assert (await client.get(f"/dav/test/{client_id}.md")).content == original
    async with db.connection() as conn:
        client_entry = present(await store.catalog_item(conn, client_id))
        transcript_entry = present(await store.catalog_item(conn, ocr_id(resource_id)))
        assert client_entry["origin"] == "sync"
        assert transcript_entry["origin"] == "ocr"
        client_source = present(await store.link(conn, client_id))["source_id"]
        transcript_source = present(await store.link(conn, ocr_id(resource_id)))["source_id"]
        assert client_source != transcript_source
        assert (client_source if first == "note" else transcript_source) == first_source
        assert present(await sources.get(conn, client_source)).title == "Client note"
        assert present(await sources.get(conn, transcript_source)).title == "Scan [OCR]"


@pytest.mark.parametrize("deleted", [False, True])
async def test_upgrade_moves_existing_ocr_and_keeps_its_source(
    raw_db: Sandbox, deleted: bool
) -> None:
    resource_id = uuid4().hex
    old_id = uuid5(NAMESPACE_URL, f"joplin:ocr:{resource_id}").hex
    async with raw_db.connection() as conn:
        await migrations.migrate(conn, versions={m.version for m in migrations.discover()} - {31})
        async with transaction(conn):
            source = await sources.create(conn, SourceCreate(kind="file", title="Old OCR"))
            transcript = Item(old_id, 1, "Old OCR", "transcript", {"ocr_resource_id": resource_id})
            await store.catalog_put(conn, transcript, "a" * 64, "joplin:import", origin="ocr")
            await store.save_link(conn, old_id, source_id=source.id)
            if deleted:
                await execute(
                    conn, "update joplin_catalog set deleted=1 where item_id=:id", {"id": old_id}
                )
            resource = Item(
                resource_id, 4, "Scan", "", {"mime": "application/pdf", "ocr_text": "transcript"}
            )
            await store.catalog_put(conn, resource, "b" * 64, "joplin:import", origin="import")
        assert await migrations.migrate(conn, versions={31}) == [31]
        new_id = ocr_id(resource_id)
        assert await store.link(conn, old_id) is None
        assert await store.catalog_item(conn, old_id) is None
        assert present(await store.link(conn, new_id))["source_id"] == source.id
        entry = present(await store.catalog_item(conn, new_id))
        assert entry["dirty"] == 1
        async with transaction(conn):
            graph = Graph(await store.catalog(conn, graph_only=True))
            await project(conn, entry, graph, [], False)
        repaired = present(await store.catalog_item(conn, new_id))
        assert repaired["item_data"]["id"] == new_id
        assert bool(repaired["deleted"]) == deleted
        assert present(await store.link(conn, new_id))["source_id"] == source.id
