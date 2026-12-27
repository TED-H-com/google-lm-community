"""Gateway -> real worker -> public source/search API integration (no Joplin binary)."""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from conftest import Sandbox, present
from ingest_support import documents
from joplin_support import NotebookAPI
from test_joplin import STAMP, note, put
from test_joplin import client as client
from test_joplin_archive import archive

from glm.jobs.worker import Worker
from glm.joplin.archive import stage
from glm.joplin.format import serialize
from glm.store import sources


async def work(db: Sandbox) -> None:
    worker = Worker(db.registry)
    try:
        for _ in range(30):
            if not await worker.tick():
                return
            await worker.drain()
        raise AssertionError("Worker did not finish gateway/ingestion jobs")
    finally:
        worker.stop()
        await worker.drain()


async def test_dav_worker_search_and_delete(client: httpx.AsyncClient, db: Sandbox) -> None:
    api = NotebookAPI(client)
    ident = uuid4().hex
    text = "😀𠮷 臺灣天文觀測。 Observatory measurements remain traceable."
    await put(client, f"{ident}.md", note(ident, text))
    await work(db)
    (source,) = await api.sources()
    assert source["status"] == "ready", source
    assert source["metadata"]["joplin_id"] == ident
    for query in ("臺灣天文", "Observatory"):
        (hit,) = await api.search(query)
        assert hit["source"]["id"] == source["id"]
        assert hit["chunk"]["text"] == text
        await api.assert_hit_content(hit)
    await api.assert_managed(source["id"])
    response = await client.delete(f"/dav/test/{ident}.md")
    assert response.status_code == 204, response.text
    await work(db)
    assert not await api.sources()
    assert not await api.search("Observatory")


async def test_metadata_only_sync_preserves_extraction(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    api = NotebookAPI(client)
    ident, folder, destination, tag, new_tag, relation = (uuid4().hex for _ in range(6))
    body = "臺灣天文觀測紀錄 😀𠮷。 Observatory measurements remain traceable."
    await put(client, f"{folder}.md", serialize(folder, 2, "收件匣"))
    await put(client, f"{tag}.md", serialize(tag, 5, "待整理", updated_time=STAMP))
    await put(client, f"{relation}.md", serialize(relation, 6, "", note_id=ident, tag_id=tag))
    await put(client, f"{ident}.md", note(ident, body, parent_id=folder))
    await work(db)
    (before,) = await api.sources()
    assert before["status"] == "ready"
    extracted = {key: before["metadata"][key] for key in ("han_ratio", "encoding", "extraction")}
    assert 0 < extracted["han_ratio"] < 1
    assert extracted["encoding"] == "utf-8"
    assert extracted["extraction"]["method"] == "text_extraction"
    assert before["metadata"]["folder_path"] == "收件匣"
    assert before["metadata"]["tags"] == ["待整理"]
    source_id = before["id"]
    # Unknown metadata belongs to other features; obsolete gateway-owned fields
    # must still disappear when they no longer describe this item type.
    foreign = {"page_details": {"author": "研究者", "language": "zh-TW"}}
    await api.json(
        "PATCH",
        f"/sources/{source_id}",
        json={
            "metadata": {
                **foreign,
                "filename": "stale.pdf",
                "joplin_resource_sha256": "stale",
                "joplin_ocr_resource_id": "stale",
            }
        },
    )
    initial_jobs = await api.json("GET", "/jobs", params={"limit": 200})
    assert initial_jobs["next_cursor"] is None
    ingest_ids = {j["id"] for j in initial_jobs["items"] if j["kind"] == "source.ingest"}
    assert len(ingest_ids) == 1
    await put(client, f"{destination}.md", serialize(destination, 2, "研究資料"))
    await put(client, f"{new_tag}.md", serialize(new_tag, 5, "已整理", updated_time=STAMP))
    await put(client, f"{relation}.md", serialize(relation, 6, "", note_id=ident, tag_id=new_tag))
    await put(client, f"{ident}.md", note(ident, body, parent_id=destination))
    await work(db)
    for reproject in (False, True):
        if reproject:
            await api.json("POST", "/joplin/reproject")
            await work(db)
        after = await api.json("GET", f"/sources/{source_id}")
        assert after["status"] == "ready"
        assert after["current_version"] == before["current_version"]
        metadata = after["metadata"]
        assert {key: metadata[key] for key in extracted} == extracted
        assert metadata["page_details"] == foreign["page_details"]
        assert metadata["folder_path"] == "研究資料" and metadata["tags"] == ["已整理"]
        assert (
            not {"filename", "joplin_resource_sha256", "joplin_ocr_resource_id"} & metadata.keys()
        )
        current_jobs = await api.json("GET", "/jobs", params={"limit": 200})
        assert current_jobs["next_cursor"] is None
        assert {
            j["id"] for j in current_jobs["items"] if j["kind"] == "source.ingest"
        } == ingest_ids


@pytest.mark.parametrize("document", [False, True], ids=["image", "document-transcript"])
@pytest.mark.parametrize("enabled", [False, True], ids=["excluded", "included"])
async def test_resource_removes_ocr_label(
    client: httpx.AsyncClient, db: Sandbox, document: bool, enabled: bool
) -> None:
    api = NotebookAPI(client)
    ident = uuid4().hex
    await put(client, f".resource/{ident}", documents()["paper.pdf"] if document else b"image")

    async def upload(text: str) -> None:
        await put(
            client,
            f"{ident}.md",
            serialize(
                ident,
                4,
                "Scan",
                mime="application/pdf" if document else "image/png",
                file_extension="pdf" if document else "png",
                ocr_text=text,
                ocr_driver_id="7",
            ),
        )
        await work(db)

    await upload("OCRwithdrawal 辨識文字 😀𠮷")
    items = await api.sources()
    assert all(s["status"] == "ready" for s in items)
    original = next(s for s in items if s["metadata"].get("joplin_ocr_resource_id") == ident)
    assert original["metadata"]["extraction"] == {"method": "ocr", "model": "7", "by": "joplin"}
    assert await api.search("OCRwithdrawal", original["id"])
    await api.json("PATCH", f"/sources/{original['id']}", json={"enabled": enabled})
    await upload("")
    assert not await api.search("OCRwithdrawal")
    remaining = await api.sources()
    assert len(remaining) == int(document)  # The original document is still usable.
    assert all(s["metadata"]["extraction"]["method"] != "ocr" for s in remaining)
    # Withdrawn rows remain for restoration; their current metadata must not retain
    # the obsolete gateway claim either. Public list/search correctly omit them.
    async with db.connection() as conn:
        withdrawn = present(await sources.get(conn, original["id"], include_deleted=True))
    assert withdrawn.deleted_at is not None
    assert withdrawn.enabled is enabled
    assert "extraction" not in withdrawn.metadata
    assert "joplin_ocr_resource_id" not in withdrawn.metadata
    for key in ("han_ratio", "encoding"):
        assert withdrawn.metadata[key] == original["metadata"][key]
    await upload("OCRwithdrawal 辨識文字 😀𠮷")
    restored = await api.json("GET", f"/sources/{original['id']}")
    assert restored["status"] == "ready"
    assert restored["current_version"] == original["current_version"]
    assert restored["metadata"] == original["metadata"]
    assert restored["enabled"] is enabled
    assert bool(await api.search("OCRwithdrawal", original["id"])) is enabled


async def test_large_ocr_metadata_and_reproject(client: httpx.AsyncClient, db: Sandbox) -> None:
    # Long enough for actual chunking, Oracle Text and vector persistence to run;
    # this is not a whitespace-only megabyte that normalizes down to a tiny note.
    prefix = "OCRquartz 掃描證據 😀𠮷\n\n"
    text = (
        prefix
        + ("Recorded observations of the sky. " * 40000)[: 1024 * 1024 - len(prefix.encode())]
    )
    assert len(text.encode()) == 1024 * 1024
    resource, image, ident = (uuid4().hex for _ in range(3))
    pdf = documents()["paper.pdf"]
    api = NotebookAPI(client)
    db.registry.settings.shutdown_grace_seconds = 120
    await put(client, f".resource/{resource}", pdf)
    raw = serialize(
        resource,
        4,
        "Scanned evidence",
        mime="application/pdf",
        file_extension="pdf",
        size=len(pdf),
        ocr_text=text,
        ocr_driver_id="7",
        ocr_details=text,
        user_data=text,
    )
    await put(client, f"{resource}.md", raw)
    await put(client, f"{ident}.md", note(ident, f"[Scan](:/{resource})"))
    await put(client, f".resource/{image}", b"image bytes")
    await put(
        client,
        f"{image}.md",
        serialize(
            image,
            4,
            "Image title",
            filename="scan.png",
            mime="image/png",
            ocr_text="Imagequartz 影像辨識 😀𠮷",
            ocr_driver_id="",
        ),
    )
    await work(db)
    items = await api.sources()
    assert len(items) == 4
    assert all(s["status"] == "ready" for s in items), [
        (s["title"], s["status"], s["status_detail"]) for s in items
    ]
    document = next(s for s in items if s["metadata"]["joplin_id"] == resource)
    transcript = next(s for s in items if s["title"].endswith("[OCR]"))
    image_source = next(s for s in items if s["metadata"]["joplin_id"] == image)
    assert document["metadata"]["filename"] == "Scanned evidence.pdf"
    assert document["metadata"]["joplin_resource_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert document["metadata"]["size"] == len(pdf)
    assert image_source["metadata"]["filename"] == "scan.png"
    for source, model in ((transcript, "7"), (image_source, None)):
        assert source["provenance"] == "original"
        assert source["metadata"]["extraction"] == {"method": "ocr", "model": model, "by": "joplin"}
    for source in items:
        metadata = source["metadata"]
        assert len(json.dumps(metadata).encode()) < 4096
        assert (
            not {
                "joplin",
                "ocr_text",
                "ocr_details",
                "user_data",
                "encryption_applied",
                "joplin_body_range",
                "joplin_body_byte_range",
                "joplin_ocr",
            }
            & metadata.keys()
        )
    (hit,) = await api.search("OCRquartz")
    assert hit["source"]["id"] == transcript["id"]
    assert "掃描證據 😀𠮷" in hit["chunk"]["text"]
    await api.assert_hit_content(hit)
    assert (await api.search("Imagequartz"))[0]["source"]["id"] == image_source["id"]
    # Simulate metadata written by the previous gateway, then use the very same
    # reproject endpoint as the CLI. Covers both note fast path and resource path.
    for source in items:
        await api.json(
            "PATCH",
            f"/sources/{source['id']}",
            json={
                "metadata": {
                    "joplin": {"ocr_details": text, "user_data": "private"},
                    "ocr_text": text,
                    "joplin_ocr": {resource: text},
                    "joplin_body_range": [0, 10],
                    "joplin_body_byte_range": [0, 20],
                    "joplin_full_title": text,
                    "joplin_source_url": text,
                }
            },
        )
    await api.json("POST", "/joplin/reproject")
    await work(db)
    rebuilt = await api.sources()
    before = {s["id"]: s for s in items}
    for source in rebuilt:
        assert source["current_version"] == before[source["id"]]["current_version"]
        assert source["metadata"] == before[source["id"]]["metadata"]
        assert len(json.dumps(source["metadata"]).encode()) < 4096
    assert await api.search("OCRquartz", transcript["id"])
    assert (await client.get(f"/dav/test/{resource}.md")).content == raw


async def test_fractional_shared_upload_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "0.5")
    # DAV and JEX/RAW staging must use ingestion's single numeric definition.
    limit = 512 * 1024
    resource = uuid4().hex
    await put(client, f".resource/{resource}", b"x" * limit)
    response = await client.put(f"/dav/test/.resource/{resource}", content=b"x" * (limit + 1))
    assert response.status_code == 413, response.text
    assert len((await client.get(f"/dav/test/.resource/{resource}")).content) == limit
    with stage(archive({f"resources/{resource}.txt": b"x" * limit})) as entries:
        assert len(entries) == 1
    with pytest.raises(ValueError, match="limit"):
        with stage(archive({f"resources/{resource}.txt": b"x" * (limit + 1)})):
            pass
    (tmp_path / "resources").mkdir()
    (tmp_path / "resources" / resource).write_bytes(b"x" * (limit + 1))
    # A dedicated RAW root avoids unrelated fixture files in tmp_path.
    with pytest.raises(ValueError, match="limit"):
        with stage(tmp_path / "resources"):
            pass
