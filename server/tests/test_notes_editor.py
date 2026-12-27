import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from conftest import Sandbox
from test_ingest_pipeline import work

from glm.answer.types import Citation, Message
from glm.api.app import create_app
from glm.db.sql import transaction
from glm.dto import SourcePatch
from glm.notes.from_answer import from_answer
from glm.notes.links import parse_passage, passage_url
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import sources

BASE = "/api/v1/notebooks/test"


def test_answer_links(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://research.example/prefix/")
    citation = Citation(
        marker=1,
        chunk_id="chunk",
        source_id="source",
        source_title="研究 [臺灣]",
        source_kind="text",
        provenance="original",
        version=2,
        char_start=2,
        char_end=5,
        page_from=None,
        page_to=None,
        heading_path=None,
        quote="😀𠮷\n證據",
    )
    message = Message(
        id="message",
        thread_id="thread",
        role="assistant",
        status="completed",
        content="依據 [1]。\n\n`[1]` [existing](https://example.org)\n\n```\n[1]\n```",
        citations=[citation],
        created_at=datetime.now(UTC),
    )
    text = from_answer(message, "test")
    assert "依據 [1](https://research.example/prefix/n/test/passage?" in text
    assert "`[1]`" in text and "```\n[1]\n```" in text
    assert "> 😀𠮷\n> 證據" in text
    assert "<!-- glm:derived -->" in text
    link = passage_url("test", "source", 2, 2, 5)
    assert parse_passage(link, "test") == {
        "source_id": "source",
        "version": 2,
        "char_start": 2,
        "char_end": 5,
    }


async def test_note_roundtrip_concurrency_and_external_edits(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://test"
    ) as client:
        text = "\ufeff# 臺灣 😀𠮷\n\nEnglish evidence.  \n\n\n- [ ] 待辦\n"
        response = await client.post(BASE + "/notes", json={"title": "筆記", "text": text})
        assert response.status_code == 202, response.text
        initial = response.json()
        ident = initial["id"]
        url = BASE + f"/sources/{ident}/text"
        assert (await client.get(BASE + f"/notes/{ident}")).json()["text"] == text
        await work(db)
        opened = (await client.get(BASE + f"/notes/{ident}")).json()
        assert opened["text"] == text  # editor reads raw Markdown, not normalized extraction
        body = {
            "text": text + "first",
            "base_version": opened["base_version"],
            "base_revision": opened["revision"],
        }
        first, second = await asyncio.gather(
            client.put(url, json=body), client.put(url, json={**body, "text": text + "second"})
        )
        assert sorted([first.status_code, second.status_code]) == [202, 409]
        conflict = first if first.status_code == 409 else second
        assert conflict.json()["code"] == "version_conflict"
        assert conflict.json()["current_version"] == 1
        # No worker tick: a version-only client also cannot clobber the queued draft.
        assert (
            await client.put(url, json={"text": "overwrite", "base_version": 1})
        ).status_code == 409
        latest = (await client.get(BASE + f"/notes/{ident}")).json()
        assert latest["text"] in [text + "first", text + "second"]
        # Explicit keep mine uses the latest fence; keep both creates a distinct note.
        result = await client.put(
            url,
            json={
                "text": text + "mine",
                "base_version": latest["base_version"],
                "base_revision": latest["revision"],
            },
        )
        assert result.status_code == 202
        copy = (
            await client.post(BASE + "/notes", json={"title": "Copy", "text": text + "mine"})
        ).json()
        assert copy["id"] != ident
        await work(db)
        found = await search(
            db.registry,
            db.slug,
            SearchRequest(query="English evidence", mode="text", include_derived=False),
        )
        assert ident in {hit.source.id for hit in found.hits}
        # Legacy clients retain their explicit unconditional edit behavior.
        assert (
            await client.put(url, json={"text": "External Joplin-compatible Markdown 😀𠮷"})
        ).status_code == 202
        await work(db)
        assert (await client.get(BASE + f"/notes/{ident}")).json()[
            "text"
        ] == "External Joplin-compatible Markdown 😀𠮷"
        async with db.connection() as conn, transaction(conn):
            await sources.update(conn, ident, SourcePatch(metadata={"managed_by": "joplin"}))
        assert (await client.put(url, json={"text": "blocked"})).json()["code"] == "source_managed"


async def test_attachments_citations_pin_and_derived(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://test"
    ) as client:
        original = (
            await client.post(
                BASE + "/sources",
                json={
                    "kind": "text",
                    "title": "Evidence",
                    "text": "甲😀𠮷乙\nEvidence for city cooling.",
                },
            )
        ).json()["source"]["id"]
        await work(db)
        link = passage_url("test", original, 1, 1, 3)
        text = f"## Study\n\n> 😀𠮷\n>\n> — [Evidence]({link})\n"
        note = (await client.post(BASE + "/notes", json={"title": "Study", "text": text})).json()
        await work(db)
        content = (
            await client.get(BASE + f"/sources/{original}/content?version=1&start=1&end=3")
        ).json()
        assert content["text"] == "😀𠮷"
        assert (await client.get(BASE + f"/notes/citing/{original}")).json()["items"][0][
            "id"
        ] == note["id"]
        assert (
            await client.patch(BASE + f"/notes/{note['id']}/pin", json={"pinned": True})
        ).status_code == 200
        items = (await client.get(BASE + "/notes?q=Study&sort=title")).json()["items"]
        assert items[0]["metadata"]["notes_pinned"] is True
        result = await client.post(
            BASE + "/notes/attachments",
            files={"file": ("note.html", b"<script>alert(1)</script>", "text/html")},
        )
        assert result.status_code == 201, result.text
        download = await client.get(result.json()["url"])
        assert download.content == b"<script>alert(1)</script>"
        assert download.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in download.headers["content-security-policy"]
        assert download.headers["content-disposition"].startswith("attachment;")
        assert len((await client.get(BASE + "/sources")).json()["items"]) == 2
        await client.put(
            BASE + f"/sources/{note['id']}/text",
            json={"text": text + "\n<!-- glm:derived -->\n模型撰寫"},
        )
        await work(db)
        assert (await client.get(BASE + f"/notes/{note['id']}")).json()["provenance"] == "derived"
        # Removing the marker cannot turn model-authored content into independent evidence.
        await client.put(BASE + f"/sources/{note['id']}/text", json={"text": text})
        await work(db)
        assert (await client.get(BASE + f"/notes/{note['id']}")).json()["provenance"] == "derived"


async def test_editor_markdown_through_joplin_and_back(db: Sandbox) -> None:
    from conftest import present
    from test_joplin import drain
    from test_joplin import note as joplin_note

    from glm.joplin import writeback
    from glm.joplin.format import parse
    from glm.store import joplin

    db.registry.settings.auth_disabled = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://test"
    ) as client:
        settings = (await client.post(BASE + "/joplin/enable")).json()
        target = "/n/test/passage?source=example&version=1&start=1&end=3"
        text = f"# 研究\n\n甲😀𠮷乙。 [1]({target})\n\n> 😀𠮷\n>\n> — [來源]({target})"
        created = (await client.post(BASE + "/notes", json={"title": "研究", "text": text})).json()
        await work(db)
        async with db.connection() as conn, transaction(conn):
            assert await writeback.publish(conn, created["id"])
            link = present(await joplin.source_link(conn, created["id"]))
            item = parse(present(await joplin.get_bytes(conn, f"{link['item_id']}.md")))
            assert item.body == text
        raw = await client.get(
            f"/dav/test/{item.id}.md",
            auth=httpx.BasicAuth(settings["username"], settings["password"]),
        )
        assert parse(raw.content).body == text
        changed = text + "\n\n從 Joplin 編輯。"
        result = await client.put(
            f"/dav/test/{item.id}.md",
            content=joplin_note(item.id, changed, parent_id=item.props["parent_id"]),
            auth=httpx.BasicAuth(settings["username"], settings["password"]),
        )
        assert result.status_code in {201, 204}
        await drain(db)
        await work(db)
        reopened = (await client.get(BASE + f"/notes/{created['id']}")).json()
        assert reopened["text"] == changed
        assert reopened["metadata"]["managed_by"] == "joplin"


async def test_title_only_edits_are_fenced_while_job_is_deduplicated(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://test"
    ) as client:
        note = (
            await client.post(BASE + "/notes", json={"title": "First", "text": "Same text"})
        ).json()
        body = {"text": note["text"], "base_version": 0, "base_revision": note["revision"]}
        path = BASE + f"/sources/{note['id']}/text"
        assert (await client.put(path, json={**body, "title": "Second"})).status_code == 202
        assert (await client.put(path, json={**body, "title": "Third"})).status_code == 409


async def test_new_note_creation_can_be_retried_without_a_duplicate(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = True
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://test"
    ) as client:
        body = {"title": "Retry", "text": "Uncertain response", "creation_key": "unique-client-key"}
        first, retry = await asyncio.gather(
            client.post(BASE + "/notes", json=body), client.post(BASE + "/notes", json=body)
        )
        assert first.status_code == retry.status_code == 202
        assert first.json()["id"] == retry.json()["id"]
        assert len((await client.get(BASE + "/notes")).json()["items"]) == 1
