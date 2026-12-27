"""Caller text intent and in-place passage rebuilds, using real Oracle storage."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import Sandbox, present
from ingest_support import http_peer
from test_cli import invoke
from test_ingest_pipeline import claimed, finish, work

from glm.answer.types import Citation, ModelRef
from glm.api.app import create_app
from glm.db.sql import transaction
from glm.dto import SourceCreate, SourcePatch, TokenCreate
from glm.embed import FakeEmbedder
from glm.ingest import service
from glm.ingest.chunk import chunk_text
from glm.ingest.extract import extract, normalize, sniff
from glm.jobs.handlers.reprocess import reprocess as sweep
from glm.store import blobs, chat, chunks, ingestion, jobs, sources, tokens, vectors

MARKDOWN_CASES = [
    "# HTML guide\n\n```html\n<html><body>quoted code</body></html>\n```\n",
    "# Headings\n\nWrite `<h1>` and **bold**; preserve created_time.\n",
    "# Quoted page\n\nBefore the example.\n\n"
    "<!doctype html><html><head><title>Example</title></head>"
    "<body><article>Example</article></body></html>\n\nAfter the example.\n",
    "# Layout\n\nA `<main>` holds content and an `<h2>` labels it.\n",
    "# Design\n\nA <h6> element does not replace Markdown **emphasis**.\n",
]


@pytest.mark.parametrize("text", MARKDOWN_CASES)
def test_markdown_is_not_html(text: str) -> None:
    for declared in ("text/markdown", "text/html", "application/octet-stream", None):
        result = extract(text.encode(), "document.md", declared)
        assert result.media_type == "text/markdown" and result.text == normalize(text)
    assert extract(text.encode(), declared="text/plain").text == normalize(text)


@pytest.mark.parametrize("prefix", ["", "\ufeff \n", '<?xml version="1.0"?>\n<!-- comment -->\n'])
def test_html_requires_a_document_start(prefix: str) -> None:
    text = prefix + "<!doctype html><html><body><p>臺灣證據</p></body></html>"
    assert extract(text.encode()).media_type == "text/html"
    assert extract(text.encode(), declared="text/plain").text == normalize(text.lstrip("\ufeff"))
    assert (
        extract(b"<article><h1>HTML fragment</h1><p>Evidence</p></article>", "page.html").media_type
        == "text/html"
    )
    assert sniff(b"Before <html> quoted HTML") == "text/plain"
    assert sniff(b"<main>fragment</main>") == "text/plain"
    for media in ("application/javascript", "application/typescript", "application/rss+xml"):
        assert (
            extract(b"const example = '<main>';", "https://example.com/source", media).text
            == "const example = '<main>';"
        )
    assert sniff(b"{}", "note.md", "text/markdown") == "text/markdown"
    assert sniff(b"<html>literal</html>", "source.xml") == "application/xml"
    assert extract(b"a\tb\n1\t2", "sheet.tsv").media_type == "text/tab-separated-values"


async def test_producer_text_and_ocr_metadata(db: Sandbox) -> None:
    supplied = {"method": "ocr", "model": "client-ocr", "by": "joplin"}
    ids = []
    async with db.connection() as conn, transaction(conn):
        for i, text in enumerate(
            ["A typed <main> and **bold** 😀𠮷.", 'Joplin <img src=":/resource"> created_time.']
        ):
            result = await service.create(
                conn,
                SourceCreate(
                    kind="note",
                    title="literal.html",
                    media_type="text/markdown",
                    metadata={"extraction": supplied, "managed_by": "joplin"} if i else {},
                ),
                text.encode(),
            )
            ids.append((result["source"]["id"], text))
    await work(db)
    async with db.connection() as conn, transaction(conn):
        for source_id, text in ids:
            assert (await ingestion.version(conn, source_id))["text_content"] == text
            assert (await ingestion.detail(conn, source_id))["media_type"] == "text/markdown"
        assert (await ingestion.detail(conn, ids[1][0]))["metadata"]["extraction"] == supplied
        # The gateway's public helper must continue working for model-authored notes.
        await ingestion.mark_derived(conn, ids[1][0])
        await service.reprocess(conn, ids[1][0])
    await work(db)
    async with db.connection() as conn:
        value = await ingestion.detail(conn, ids[1][0])
        assert value["metadata"]["extraction"] == supplied and value["provenance"] == "derived"


async def test_raw_markdown_url_and_reprocess_without_fetch(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    calls = []
    text = MARKDOWN_CASES[2]

    def serve(path, *_):
        calls.append(path)
        if path == "/download":
            return 302, {"Location": "/raw.md?download=1"}, b""
        return 200, {"Content-Type": "text/plain"}, text.encode()

    async with http_peer(serve) as base:
        async with db.connection() as conn, transaction(conn):
            result = await service.create(
                conn,
                SourceCreate(kind="url", title="Custom title", origin_uri=base + "/download"),
            )
        source_id = result["source"]["id"]
        await work(db)
        fetched_calls = len(calls)  # the worker may safely retry the initial fetch
    async with db.connection() as conn, transaction(conn):
        assert (await ingestion.detail(conn, source_id))["media_type"] == "text/markdown"
        await service.reprocess(conn, source_id)
    await work(db)  # original HTTP server is closed: reprocess must use retained bytes
    async with db.connection() as conn:
        assert (await ingestion.version(conn, source_id))["text_content"] == normalize(text)
        assert (await ingestion.detail(conn, source_id))["status"] == "ready"
        assert (await ingestion.detail(conn, source_id))["media_type"] == "text/markdown"
    assert fetched_calls >= 2 and len(calls) == fetched_calls


async def test_reprocess_replaces_passages_and_preserves_citation(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import glm.jobs.handlers.ingest as handler

    original_chunker = handler.chunk_text

    def smaller(*args: Any, **kwargs: Any):
        return original_chunker(*args, **kwargs, target_tokens=120)

    monkeypatch.setattr(handler, "chunk_text", smaller)
    text = "# Evidence\n\n" + "臺灣😀𠮷 research evidence preserves original source text. " * 100
    async with db.connection() as conn, transaction(conn):
        value = await service.create(
            conn, SourceCreate(kind="note", media_type="text/markdown"), text.encode()
        )
    source_id = value["source"]["id"]
    await work(db)
    async with db.connection() as conn, transaction(conn):
        before = await chunks.list_version(conn, source_id, 1)
        source_before = await ingestion.detail(conn, source_id)
        quote = before[0].text_content[2:40]
        citation = Citation(
            marker=1,
            chunk_id=before[0].id,
            source_id=source_id,
            source_title=None,
            source_kind="note",
            provenance="original",
            version=1,
            char_start=2,
            char_end=40,
            page_from=None,
            page_to=None,
            heading_path="Evidence",
            quote=quote,
        )
        thread = await chat.create_thread(conn, "Preserved citation")
        _, message = await chat.start_exchange(
            conn, thread.id, "Question", ModelRef(profile="fake", provider="fake", model="fake")
        )
        message.status, message.citations = "completed", [citation]
        await chat.finish(conn, message, {})
        # Simulate an older source with no language hint, without changing its original.
        await sources.update(conn, source_id, SourcePatch(metadata={}))
        await service.enqueue(
            conn, source_id, value["job"].payload["raw_sha256"], "text/markdown", "refresh"
        )
    monkeypatch.setattr(handler, "chunk_text", original_chunker)
    await work(db)
    async with db.connection() as conn, transaction(conn):
        assert [c.id for c in await chunks.list_version(conn, source_id, 1)] == [
            c.id for c in before
        ]
        await sources.update(conn, source_id, SourcePatch(metadata={}))
        await service.reprocess(conn, source_id)
    await work(db)
    async with db.connection() as conn:
        after = await chunks.list_version(conn, source_id, 1)
        source = await ingestion.detail(conn, source_id)
        assert len(after) < len(before) and not {c.id for c in after} & {c.id for c in before}
        assert "".join(c.text_content for c in after) == normalize(text)
        assert (
            source["current_version"] == 1 and len(await ingestion.versions(conn, source_id)) == 1
        )
        assert source["last_changed_at"] == source_before["last_changed_at"]
        assert source["metadata"]["han_ratio"] > 0
        saved = (await chat.get_message(conn, message.id)).citations[0]
        assert saved.available and saved.quote == await chunks.read_range(
            conn, source_id, saved.version, saved.char_start, saved.char_end
        )
        active = await vectors.active(conn)
        assert (await ingestion.embedding_progress(conn, active.id)) == (len(after), len(after))
        hits = await vectors.nearest(conn, await FakeEmbedder().embed_query("research"), 100)
        assert {h.chunk.id for h in hits} == {c.id for c in after}
        print("REPROCESS", len(before), "->", len(after), "passages; version 1; citation available")


@pytest.mark.parametrize("kind", ["file", "note"])
async def test_reprocess_atomic_failure_and_changed_extraction(db: Sandbox, kind: str) -> None:
    raw = MARKDOWN_CASES[2].encode()
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, raw, "text/html")
        source = await sources.create(
            conn,
            SourceCreate(
                kind=kind,
                title="legacy.md",
                media_type="text/html",
                metadata={"filename": "legacy.md"},
            ),
        )
        initial = await service.enqueue(conn, source.id, blob.sha256, "text/markdown", "create")
        await jobs.cancel(conn, initial.id)
        old = "Old lossy HTML extraction"
        old_chunks = chunk_text(old)
        await sources.add_version(
            conn,
            source.id,
            old,
            old_chunks,
            raw_sha256=blob.sha256,
            embeddings=await FakeEmbedder().embed_documents([c.text_content for c in old_chunks]),
        )
    async with db.connection() as conn, transaction(conn):
        before = await chunks.list_version(conn, source.id, 1)
        with pytest.raises(ValueError, match="finite vector"):
            await sources.add_version(
                conn, source.id, old, old_chunks, replace_chunks=True, embeddings=[[0.0]]
            )
        assert [c.id for c in await chunks.list_version(conn, source.id, 1)] == [
            c.id for c in before
        ]
        assert (await ingestion.version(conn, source.id))["text_content"] == old
        await service.reprocess(conn, source.id)
    await work(db)
    async with db.connection() as conn:
        assert (await ingestion.detail(conn, source.id))["current_version"] == 2
        assert (await ingestion.version(conn, source.id))["text_content"] == normalize(raw.decode())
        assert await chunks.read_range(conn, source.id, 1, 0, len(old)) == old
        assert not await chunks.list_version(conn, source.id, 1)


async def test_reprocess_api_cli_and_sweep_resume(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    base = "/api/v1/notebooks/test/sources"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        a = (await client.post(base, json={"kind": "note", "text": "First evidence 😀𠮷"})).json()[
            "source"
        ]["id"]
        b = (await client.post(base, json={"kind": "note", "text": "Second evidence"})).json()[
            "source"
        ]["id"]
        await work(db)
        single = await client.post(f"{base}/{a}/reprocess")
        assert (
            single.status_code == 202 and single.json()["job"]["payload"]["reason"] == "reprocess"
        )
        await work(db)
        assert (await client.post(base + "/missing/reprocess")).status_code == 404
        missing_created = (
            await client.post(
                base, json={"kind": "url", "url": "https://example.com/never-fetched"}
            )
        ).json()
        missing = missing_created["source"]["id"]
        assert (await client.post(f"{base}/{missing}/reprocess")).json()["job"][
            "id"
        ] == missing_created["job"]["id"]
        async with db.connection() as conn, transaction(conn):
            await jobs.cancel(conn, missing_created["job"]["id"])
        assert (await client.post(f"{base}/{missing}/reprocess")).json()[
            "code"
        ] == "source_raw_missing"
        # Delete the unfetched URL so this local-only test can never make that network request.
        assert (await client.delete(f"{base}/{missing}")).status_code == 204
        assert (await client.post(base + "/reprocess")).status_code == 422
        bulk = await client.post(base + "/reprocess?all=true")
        assert bulk.status_code == 202
        job_id = bulk.json()["job"]["id"]
        assert (await invoke(db, "source", "reprocess", "test", "--all"))["id"] == job_id
        ctx = await claimed(db, "notebook.reprocess")
        original = service.reprocess
        calls = []

        async def interrupted(conn, source_id, actor=None):
            calls.append(source_id)
            if len(calls) == 2:
                raise RuntimeError("interrupted sweep")
            return await original(conn, source_id, actor)

        monkeypatch.setattr(service, "reprocess", interrupted)
        with pytest.raises(RuntimeError, match="interrupted sweep"):
            await sweep(ctx, ctx.job.payload)
        async with db.connection() as conn, transaction(conn):
            assert present(await jobs.get(conn, job_id)).progress["queued"] == 1
            await jobs.fail(conn, ctx.job, "test interruption", backoff_seconds=0)
        monkeypatch.setattr(service, "reprocess", original)
        result = await finish(await claimed(db, "notebook.reprocess"), sweep)
        assert result == {"queued": 2, "skipped": 0, "already_queued": 0}
        assert (await invoke(db, "jobs", "test", "--job-id", job_id))["progress"]["fraction"] == 1
        await work(db)
        assert (await invoke(db, "source", "reprocess", "test", b))["payload"][
            "reason"
        ] == "reprocess"
        await work(db)
        # New endpoints require write, matching refresh.
        async with db.connection() as conn, transaction(conn):
            token = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        db.registry.settings.auth_disabled = False
        client.headers["Authorization"] = "Bearer " + token.token
        assert (await client.post(f"{base}/{a}/reprocess")).status_code == 403
        assert (await client.post(base + "/reprocess?all=true")).status_code == 403
    await app.state.token_usage.close()


async def test_unsupported_type_status_detail(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        value = await service.create(
            conn,
            SourceCreate(kind="file", title="binary.csv"),
            b"\x7fELF\0\x01\x02\x03" + bytes(range(256)),
        )
    ctx = await claimed(db)
    with pytest.raises(ValueError, match="Detected unsupported type application/octet-stream"):
        await finish(ctx)
    async with db.connection() as conn:
        source = await ingestion.detail(conn, value["source"]["id"])
        assert source["status"] == "failed"
        assert "upload a text, Markdown" in source["status_detail"]
        print("UNSUPPORTED", source["status_detail"])


async def test_review_document_measurements(db: Sandbox) -> None:
    root = (await asyncio.to_thread(Path(__file__).resolve)).parents[2]
    paths = [
        "docs/INSTALL.md",
        "docs/INSTALL.zh-TW.md",
        "docs/api/joplin.md",
        "docs/DEVELOPMENT.md",
        "web/DESIGN.md",
    ]
    originals = []
    for name in paths:
        raw = await asyncio.to_thread((root / name).read_bytes)
        async with db.connection() as conn, transaction(conn):
            value = await service.create(
                conn,
                SourceCreate(
                    kind="file",
                    title=Path(name).name,
                    media_type="text/markdown",
                    metadata={"filename": Path(name).name},
                ),
                raw,
            )
        originals.append((name, raw.decode(), value["source"]["id"]))
    await work(db)
    async with db.connection() as conn:
        for name, text, source_id in originals:
            source = await ingestion.detail(conn, source_id)
            assert source["status"] == "ready", source["status_detail"]
            version = await ingestion.version(conn, source_id)
            assert version["text_content"] == normalize(text)
            assert source["media_type"] == "text/markdown"
            print(
                "DOCUMENT",
                name,
                len(text),
                len(version["text_content"]),
                source["media_type"],
                source["stats"]["chunk_count"],
            )


async def test_explicit_reprocess_supersedes_weaker_same_key_job(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        value = await service.create(conn, SourceCreate(kind="note"), b"Original evidence")
    source_id = value["source"]["id"]
    await work(db)
    async with db.connection() as conn, transaction(conn):
        refresh = await service.enqueue(
            conn, source_id, value["job"].payload["raw_sha256"], "text/markdown", "refresh"
        )
    old = await claimed(db)
    async with db.connection() as conn, transaction(conn):
        replacement = await service.reprocess(conn, source_id)
        assert replacement.id != refresh.id and replacement.dedupe_key == refresh.dedupe_key
        assert present(await jobs.get(conn, refresh.id)).state == "cancelled"
        assert (await service.reprocess(conn, source_id)).id == replacement.id
    from glm.jobs.handlers.ingest import ingest

    assert await ingest(old, old.job.payload) == {"superseded": True}
    await work(db)
    async with db.connection() as conn:
        assert present(present(await jobs.get(conn, replacement.id)).result)["reprocessed"]
        assert (await ingestion.detail(conn, source_id))["current_version"] == 1


async def test_upload_types_and_binary_fetch(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    base = "/api/v1/notebooks/test/sources"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        cases = [
            (
                "page.html",
                b"<article><h1>Evidence</h1><p>Original article</p></article>",
                "text/html",
            ),
            (
                "download",
                b"<!doctype html><html><body><p>Original page</p></body></html>",
                "text/html",
            ),
            ("source.md", MARKDOWN_CASES[0].encode(), "text/markdown"),
        ]
        pending = []
        for name, data, media in cases:
            response = await client.post(
                base + "/upload", files={"file": (name, data, "application/octet-stream")}
            )
            assert response.status_code == 202
            pending.append((response.json()["source"]["id"], data, media))
        await work(db)
        for source_id, data, media in pending:
            source = (await client.get(base + "/" + source_id)).json()
            assert source["status"] == "ready" and source["media_type"] == media
            if media == "text/markdown":
                assert (await client.get(base + "/" + source_id + "/content")).json()[
                    "text"
                ] == normalize(data.decode())
        async with http_peer(
            lambda *_: (200, {"Content-Type": "text/plain"}, bytes(range(256)))
        ) as url:
            value = (await client.post(base, json={"kind": "url", "url": url})).json()
            ctx = await claimed(db)
            with pytest.raises(
                ValueError, match="Detected unsupported type application/octet-stream"
            ):
                await finish(ctx)
            source = (await client.get(base + "/" + value["source"]["id"])).json()
            assert (
                source["status"] == "failed"
                and "upload a text, Markdown" in source["status_detail"]
            )
    await app.state.token_usage.close()


async def test_reprocess_retained_captions(db: Sandbox) -> None:
    metadata = {"extraction": {"method": "captions", "model": None}, "caption_language": "zh-TW"}
    raw = '<transcript><text start="1.5" dur="2">臺灣😀𠮷證據</text></transcript>'.encode()
    async with db.connection() as conn, transaction(conn):
        value = await service.create(
            conn,
            SourceCreate(
                kind="url",
                origin_uri="https://www.youtube.com/watch?v=local-fixture",
                metadata=metadata,
            ),
            raw,
        )
    await work(db)
    async with db.connection() as conn, transaction(conn):
        before = await ingestion.version(conn, value["source"]["id"])
        await service.reprocess(conn, value["source"]["id"])
    await work(db)
    async with db.connection() as conn:
        after = await ingestion.version(conn, value["source"]["id"])
        assert after["version"] == 1 and after["text_content"] == "臺灣😀𠮷證據"
        assert after["structure"] == before["structure"]
        assert after["structure"]["segments"][0]["start_seconds"] == 1.5
        source = await ingestion.detail(conn, value["source"]["id"])
        assert source["metadata"]["extraction"] == metadata["extraction"]
        assert source["provenance"] == "original"


async def test_explicit_html_note_from_producer(db: Sandbox) -> None:
    raw = b"<html><body><h1>Research</h1><p>HTML-authored note</p></body></html>"
    async with db.connection() as conn, transaction(conn):
        value = await service.create(
            conn,
            SourceCreate(
                kind="note",
                media_type="text/html",
                title="A note.md",
                metadata={"managed_by": "joplin"},
            ),
            raw,
        )
    await work(db)
    async with db.connection() as conn, transaction(conn):
        version = await ingestion.version(conn, value["source"]["id"])
        assert version["text_content"] == "# Research\n\nHTML-authored note"
        await service.reprocess(conn, value["source"]["id"])
    await work(db)
    async with db.connection() as conn:
        assert (await ingestion.detail(conn, value["source"]["id"]))["media_type"] == "text/html"
        assert (await ingestion.version(conn, value["source"]["id"]))["version"] == 1
