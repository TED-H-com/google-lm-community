"""Regression tests for reprocessing when an ingest of newer bytes is queued or running."""

import asyncio
import hashlib
from typing import Any

import httpx
import pytest
from conftest import Sandbox, present
from ingest_support import http_peer
from test_cli import invoke
from test_ingest_pipeline import claimed, finish, work

from glm.api.app import create_app
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.jobs.handlers.ingest import ingest
from glm.jobs.handlers.reprocess import reprocess as reprocess_notebook
from glm.store import blobs, chunks, ingestion, jobs


async def test_cli_wait_follows_deferred_note_rebuild(db: Sandbox) -> None:
    text = "Note with unchanged normalized text"
    async with db.connection() as conn, transaction(conn):
        created = await service.create(conn, SourceCreate(kind="note"), text.encode())
        sid = created["source"]["id"]
    await finish(await claimed(db))
    async with db.connection() as conn, transaction(conn):
        edit = await service.edit(conn, sid, text + "\n", None, "owner")
    pending = edit["job"]

    async def settle() -> str:
        while True:
            async with db.connection() as conn:
                if await ingestion.deferred_reprocess_actor(conn, pending.id):
                    break
            await asyncio.sleep(0.05)
        result = await finish(await claimed(db))
        child = await claimed(db)
        assert child.job.id == result["reprocess_job_id"]
        assert (await finish(child))["reprocessed"]
        return child.job.id

    async with asyncio.timeout(30):
        async with asyncio.TaskGroup() as group:
            cli = group.create_task(invoke(db, "source", "reprocess", db.slug, sid, "--wait"))
            worker = group.create_task(settle())
    assert cli.result()["id"] == worker.result()
    assert cli.result()["result"]["reprocessed"]


@pytest.mark.parametrize("timing", ["queued_bulk", "running", "after_save"])
async def test_same_text_fetch_honours_reprocess_across_save_boundary(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, timing: str
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    original = "Original evidence 研究".encode()
    wrapper = b"<html><body><p>" + original + b"</p></body></html>"
    responses = [("text/plain", original), ("text/html", wrapper)]

    def serve(*_: Any) -> tuple[int, dict[str, str], bytes]:
        media, body = responses.pop(0)
        return 200, {"Content-Type": media + "; charset=utf-8"}, body

    async with http_peer(serve) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(conn, SourceCreate(kind="url", origin_uri=base_url))
            sid = created["source"]["id"]
        await finish(await claimed(db))
        async with db.connection() as conn, transaction(conn):
            before = await chunks.list_version(conn, sid, 1)
            refresh = await service.refresh(conn, sid)
            if timing == "queued_bulk":
                await service.reprocess_all(conn, "owner")
        if timing == "queued_bulk":
            sweep = await finish(await claimed(db, "notebook.reprocess"), reprocess_notebook)
            assert sweep == {"queued": 0, "skipped": 0, "already_queued": 1}
        running = await claimed(db)
        if timing == "running":
            async with db.connection() as conn, transaction(conn):
                requested = await service.reprocess(conn, sid, "owner")
                assert requested.id == refresh.id

        result = await ingest(running, running.job.payload)
        assert not result["changed"] and not result["reprocessed"]
        async with db.connection() as conn, transaction(conn):
            if timing == "after_save":
                # Source save committed but worker has not yet marked the job complete.
                requested = await service.reprocess(conn, sid, "owner")
                assert requested.id != refresh.id
            await jobs.complete(conn, running.job, result)

    child = await claimed(db)
    assert child.job.payload["reason"] == "reprocess"
    assert child.job.created_by == "owner"
    assert child.job.payload["raw_sha256"] == hashlib.sha256(original).hexdigest()
    if timing != "after_save":
        assert result["reprocess_job_id"] == child.job.id
    async with db.connection() as conn, transaction(conn):
        assert (await service.reprocess(conn, sid)).id == child.job.id
    assert (await finish(child))["reprocessed"]
    async with db.connection() as conn:
        after = await chunks.list_version(conn, sid, 1)
        assert before and after and before[0].id != after[0].id
        detail = await ingestion.detail(conn, sid)
        assert detail["current_version"] == 1 and detail["status"] == "ready"
        assert detail["media_type"] == "text/plain"
        assert detail["metadata"]["last_checked_sha256"] == hashlib.sha256(wrapper).hexdigest()
        assert not await blobs.exists(conn, hashlib.sha256(wrapper).hexdigest())
        assert await jobs.claim(conn, "extra", kinds={"source.ingest"}) is None


async def test_reprocess_preserves_queued_and_running_newer_bytes_ingest(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="note", title="Initial Title"),
            "Initial version 1 text 😀𠮷".encode(),
        )
        source_id = created["source"]["id"]
    await work(db)

    async with db.connection() as conn, transaction(conn):
        edited = await service.edit(
            conn,
            source_id,
            "Updated version 2 text 😀𠮷",
            "Updated Title",
            "user:test",
        )
        edit_job = edited["job"]

    # 1. Direct reprocess while newer-bytes ingest is queued returns the pending job.
    async with db.connection() as conn, transaction(conn):
        direct = await service.reprocess(conn, source_id, "user:test")
        assert direct.id == edit_job.id
        assert present(await jobs.get(conn, edit_job.id)).state == "queued"

    # 2. Notebook-wide reprocess counts the source as already_queued without superseding edit_job.
    async with db.connection() as conn, transaction(conn):
        await service.reprocess_all(conn, "user:test")
    sweep_ctx = await claimed(db, "notebook.reprocess")
    sweep_result = await finish(sweep_ctx, reprocess_notebook)
    assert sweep_result == {"queued": 0, "skipped": 0, "already_queued": 1}

    # 3. Direct reprocess and refresh while newer-bytes ingest is running return the running job.
    running_ctx = await claimed(db, "source.ingest")
    assert running_ctx.job.id == edit_job.id

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    base = f"/api/v1/notebooks/test/sources/{source_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp_reproc = await client.post(f"{base}/reprocess")
        assert resp_reproc.status_code == 202
        assert resp_reproc.json()["job"]["id"] == edit_job.id

        resp_refresh = await client.post(f"{base}/refresh")
        assert resp_refresh.status_code == 202
        assert resp_refresh.json()["job"]["id"] == edit_job.id
    await app.state.token_usage.close()

    # 4. Finishing the running ingest publishes version 2 with the updated text.
    out = await finish(running_ctx, ingest)
    assert out.get("superseded") is not True
    await work(db)

    async with db.connection() as conn:
        detail = await ingestion.detail(conn, source_id)
        ver = await ingestion.version(conn, source_id)
        assert detail["status"] == "ready"
        assert detail["current_version"] == 2
        assert detail["title"] == "Updated Title"
        assert ver["text_content"] == "Updated version 2 text 😀𠮷"


async def test_reprocess_preserves_initial_queued_create_ingest(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="note", title="Brand New"),
            b"First upload bytes",
        )
        source_id = created["source"]["id"]
        create_job = created["job"]
        assert create_job is not None

        reproc = await service.reprocess(conn, source_id, "user:test")
        assert reproc.id == create_job.id
        assert present(await jobs.get(conn, create_job.id)).state == "queued"

    await work(db)
    async with db.connection() as conn:
        detail = await ingestion.detail(conn, source_id)
        ver = await ingestion.version(conn, source_id)
        assert detail["status"] == "ready"
        assert detail["current_version"] == 1
        assert ver["text_content"] == "First upload bytes"


async def test_reprocess_while_url_fetch_refresh_queued(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    response_body = ["Initial v1 content"]

    def handler(*_: Any) -> tuple[int, dict[str, str], bytes]:
        return (200, {"Content-Type": "text/plain; charset=utf-8"}, response_body[0].encode())

    async with http_peer(handler) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base_url + "/doc"),
            )
            source_id = created["source"]["id"]
        await work(db)

        response_body[0] = "Updated v2 content from URL"
        async with db.connection() as conn, transaction(conn):
            refresh_job = await service.refresh(conn, source_id, "user:test")

        async with db.connection() as conn, transaction(conn):
            direct = await service.reprocess(conn, source_id, "user:test")
            assert direct.id == refresh_job.id
            assert present(await jobs.get(conn, refresh_job.id)).state == "queued"

        await work(db)
        async with db.connection() as conn:
            detail = await ingestion.detail(conn, source_id)
            ver = await ingestion.version(conn, source_id)
            assert detail["status"] == "ready"
            assert detail["current_version"] == 2
            assert ver["text_content"] == "Updated v2 content from URL"


async def test_notebook_reprocess_while_url_fetch_refresh_queued(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    response_body = ["Initial v1 content"]

    def handler(*_: Any) -> tuple[int, dict[str, str], bytes]:
        return (200, {"Content-Type": "text/plain; charset=utf-8"}, response_body[0].encode())

    async with http_peer(handler) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base_url + "/doc"),
            )
            source_id = created["source"]["id"]
        await work(db)

        response_body[0] = "Updated v2 content from URL"
        async with db.connection() as conn, transaction(conn):
            refresh_job = await service.refresh(conn, source_id, "user:test")
            await service.reprocess_all(conn, "user:test")

        sweep_ctx = await claimed(db, "notebook.reprocess")
        sweep_result = await finish(sweep_ctx, reprocess_notebook)
        assert sweep_result == {"queued": 0, "skipped": 0, "already_queued": 1}

        await work(db)
        async with db.connection() as conn:
            assert present(await jobs.get(conn, refresh_job.id)).state == "succeeded"
            detail = await ingestion.detail(conn, source_id)
            ver = await ingestion.version(conn, source_id)
            assert detail["status"] == "ready"
            assert detail["current_version"] == 2
            assert ver["text_content"] == "Updated v2 content from URL"


async def test_reprocess_while_url_fetch_refresh_running(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    response_body = ["Initial v1 content"]

    def handler(*_: Any) -> tuple[int, dict[str, str], bytes]:
        return (200, {"Content-Type": "text/plain; charset=utf-8"}, response_body[0].encode())

    async with http_peer(handler) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base_url + "/doc"),
            )
            source_id = created["source"]["id"]
        await work(db)

        response_body[0] = "Updated v2 content from URL"
        async with db.connection() as conn, transaction(conn):
            refresh_job = await service.refresh(conn, source_id, "user:test")

        running_ctx = await claimed(db, "source.ingest")
        assert running_ctx.job.id == refresh_job.id
        async with db.connection() as conn, transaction(conn):
            while_running = await service.reprocess(conn, source_id, "user:test")
            assert while_running.id == refresh_job.id

        out = await finish(running_ctx, ingest)
        assert out.get("superseded") is not True
        await work(db)

        async with db.connection() as conn:
            detail = await ingestion.detail(conn, source_id)
            ver = await ingestion.version(conn, source_id)
            assert detail["status"] == "ready"
            assert detail["current_version"] == 2
            assert ver["text_content"] == "Updated v2 content from URL"


async def test_reprocess_while_initial_url_create_queued(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")

    def handler(*_: Any) -> tuple[int, dict[str, str], bytes]:
        return (200, {"Content-Type": "text/plain; charset=utf-8"}, b"Initial URL bytes")

    async with http_peer(handler) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base_url + "/initial"),
            )
            source_id = created["source"]["id"]
            create_job = created["job"]
            assert create_job is not None

            reproc = await service.reprocess(conn, source_id, "user:test")
            assert reproc.id == create_job.id
            assert present(await jobs.get(conn, create_job.id)).state == "queued"

        async with db.connection() as conn, transaction(conn):
            await service.reprocess_all(conn, "user:test")
        sweep_ctx = await claimed(db, "notebook.reprocess")
        sweep_result = await finish(sweep_ctx, reprocess_notebook)
        assert sweep_result == {"queued": 0, "skipped": 0, "already_queued": 1}

        await work(db)
        async with db.connection() as conn:
            detail = await ingestion.detail(conn, source_id)
            ver = await ingestion.version(conn, source_id)
            assert detail["status"] == "ready"
            assert detail["current_version"] == 1
            assert ver["text_content"] == "Initial URL bytes"
