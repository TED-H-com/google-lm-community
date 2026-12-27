"""Imported note links are contextual projections, never edits to evidence."""

# ruff: noqa: F811
import io
import tarfile
from pathlib import Path

import httpx
import pytest
from archive_support import FAST, add_notebook, remove_notebook, target  # noqa: F401
from conftest import Sandbox

from glm.api.app import create_app
from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db.lifecycle import initialize
from glm.db.sql import one, transaction
from glm.dto import ChunkInput, SourceCreate, TokenCreate
from glm.joplin.archive import export_archive
from glm.joplin.format import parse
from glm.joplin.writeback import publish
from glm.store import joplin, notes, sources, tokens


async def test_copy_of_copy_projects_only_own_links_without_editing_text(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://original.example")
    async with db.connection() as conn, transaction(conn):
        evidence = await sources.create(conn, SourceCreate(kind="note", title="Evidence"))
        text = "A😀𠮷B"
        await sources.add_version(
            conn,
            evidence.id,
            text,
            [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
        )
        attachment = await notes.put_attachment(conn, io.BytesIO(b"image"), "x.png", "image/png")
        path = f"/n/test/passage?source={evidence.id}&version=1&start=1&end=3"
        image = f"/api/v1/notebooks/test/notes/attachments/{attachment}"
        foreign = path.replace("/n/test/", "/n/elsewhere/")
        external = "https://elsewhere.example" + path
        body = (
            f"😀𠮷 [own]({path}) [absolute](https://original.example{path}) "
            f"![image]({image}) [other]({foreign}) [external]({external})"
        )
        note = await sources.create(conn, SourceCreate(kind="note", title="Linked note"))
        await sources.add_version(
            conn, note.id, body, [ChunkInput(text_content=body, char_start=0, char_end=len(body))]
        )
        await joplin.set_enabled(conn, True)
        assert await publish(conn, note.id)
    archive = tmp_path / "links.glma"
    await export_file(db.registry, db.slug, archive, settings=FAST)
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://moved.example")
    await restore_file(db.registry, target.slug, archive, settings=FAST)
    third, name = await add_notebook(db, "third", monkeypatch)
    try:
        await initialize(db.registry, third.slug, "Third", "fake")
        for notebook in (target, third):
            if notebook is third:
                second = tmp_path / "second.glma"
                await export_file(db.registry, target.slug, second, settings=FAST)
                await restore_file(db.registry, third.slug, second, settings=FAST)
            async with notebook.connection() as conn:
                saved = await notes.snapshot(conn, note.id)
                assert saved["text"] == body
                resolved = saved.get("resolved_links", {})
                expected = "https://moved.example" + path.replace(
                    "/n/test/", f"/n/{notebook.slug}/"
                )
                assert resolved.get(path) == expected
                assert resolved.get("https://original.example" + path) == expected
                assert resolved.get(image) == "https://moved.example" + image.replace(
                    "/test/", f"/{notebook.slug}/"
                )
                assert foreign not in resolved and external not in resolved
                original = await one(
                    conn,
                    "select text_content from source_versions where source_id=:id and version=1",
                    {"id": note.id},
                )
                assert original == {"text_content": body}
                passage = await one(
                    conn,
                    "select text_content from source_versions where source_id=:id and version=1",
                    {"id": evidence.id},
                )
                assert passage and passage["text_content"][1:3] == "😀𠮷"
            output = io.BytesIO()
            await export_archive(db.registry, notebook.slug, output)
            output.seek(0)
            with tarfile.open(fileobj=output) as archive_file:
                exported = []
                for member in archive_file:
                    if member.name.endswith(".md"):
                        content = archive_file.extractfile(member)
                        assert content is not None
                        exported.append(parse(content.read()))
            exported_note = next(item for item in exported if item.title == "Linked note")
            assert f"[own]({expected})" in exported_note.body
            assert f"[other]({foreign})" in exported_note.body
            assert f"[external]({external})" in exported_note.body
            async with notebook.connection() as conn, transaction(conn):
                token = await tokens.create(conn, TokenCreate(name="sync", scopes=["joplin"]))
                link = await joplin.source_link(conn, note.id)
                assert link is not None
                item_path = f"{link['item_id']}.md"
                stored_bytes = await joplin.get_bytes(conn, item_path)
            app = create_app(registry=db.registry)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://test",
                    auth=httpx.BasicAuth("joplin", token.token),
                ) as client:
                    response = await client.get(f"/dav/{notebook.slug}/{item_path}")
                    assert response.status_code == 200, response.text
                    assert f"[own]({expected})" in parse(response.content).body
                    assert int(response.headers["content-length"]) == len(response.content)
                    head = await client.head(f"/dav/{notebook.slug}/{item_path}")
                    assert head.headers["content-length"] == response.headers["content-length"]
            finally:
                await app.state.token_usage.close()
            async with notebook.connection() as conn:
                assert await joplin.get_bytes(conn, item_path) == stored_bytes
    finally:
        await remove_notebook(db, third.slug, name)
