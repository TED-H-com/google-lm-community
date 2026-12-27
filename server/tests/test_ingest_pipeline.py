import asyncio
import json
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox, present
from ingest_support import TEXT, documents, http_peer
from test_cli import invoke

from glm.api.app import create_app
from glm.db import lifecycle
from glm.db.sql import one, transaction
from glm.dto import SourceCreate, TokenCreate
from glm.embed import FakeEmbedder, for_notebook
from glm.ingest import service
from glm.jobs.context import JobContext
from glm.jobs.handlers.ingest import ingest
from glm.jobs.handlers.reembed import reembed
from glm.jobs.worker import Worker
from glm.store import blobs, chunks, ingestion, jobs, tokens, vectors


async def work(db: Sandbox) -> None:
    worker = Worker(db.registry)
    for _ in range(30):
        if not await worker.tick():
            break
        await worker.drain()


async def claimed(db: Sandbox, kind: str = "source.ingest") -> JobContext:
    async with db.connection() as conn, transaction(conn):
        job = present(await jobs.claim(conn, "test-ingest", lease_seconds=60, kinds={kind}))
    db.registry.settings.lease_seconds = 60
    return JobContext(db.registry, db.slug, job)


async def finish(ctx: JobContext, handler=ingest) -> dict:
    value = await handler(ctx, ctx.job.payload)
    async with ctx.connection() as conn, transaction(conn):
        await jobs.complete(conn, ctx.job, value)
    return value


async def test_every_extractor_through_worker(db: Sandbox) -> None:
    ids = []
    async with db.connection() as conn, transaction(conn):
        for name, data in documents().items():
            result = await service.create(
                conn, SourceCreate(kind="file", title=name, metadata={"filename": name}), data
            )
            ids.append(result["source"]["id"])
    await work(db)
    async with db.connection() as conn:
        for source_id in ids:
            value = await ingestion.detail(conn, source_id)
            assert value["status"] == "ready", value
            assert value["stats"]["chunk_count"] > 0
            version = await ingestion.version(conn, source_id)
            passages = await chunks.list_version(conn, source_id, 1)
            assert "".join(c.text_content for c in passages) == version["text_content"]
        assert present(await one(conn, "select count(*) n from source_versions"))["n"] == len(
            documents()
        )


async def test_api_endpoints_and_errors(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    base = "/api/v1/notebooks/test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            base + "/sources", json={"kind": "note", "title": "研究", "text": TEXT}
        )
        assert response.status_code == 202, response.text
        first = response.json()
        source_id = first["source"]["id"]
        path = base + "/sources/" + source_id
        assert first["source"]["job"]["state"] == "queued"
        duplicate = await client.post(
            base + "/sources", json={"kind": "note", "title": "duplicate", "text": TEXT}
        )
        assert (
            duplicate.status_code == 200
            and duplicate.json()["duplicate"]
            and duplicate.json()["job"] is None
        )
        derived = await client.post(
            base + "/sources", json={"kind": "note", "text": TEXT, "provenance": "derived"}
        )
        assert derived.status_code == 202 and derived.json()["source"]["provenance"] == "derived"
        await work(db)
        result = (await client.get(path)).json()
        assert result["status"] == "ready" and result["job"] is None
        assert result["stats"]["char_count"] == len(TEXT)
        result = (await client.get(path + "/content", params={"start": 26, "end": 30})).json()
        assert result["text"] == TEXT[26:30]
        assert (await client.get(path + "/raw")).content == TEXT.encode()
        for range_, expected in [
            ("bytes=1-5", TEXT.encode()[1:6]),
            ("bytes=-5", TEXT.encode()[-5:]),
            ("bytes=4-", TEXT.encode()[4:]),
        ]:
            response = await client.get(path + "/raw", headers={"Range": range_})
            assert response.status_code == 206 and response.content == expected
            assert response.headers["accept-ranges"] == "bytes"
        for range_ in ["bytes=99999-", "bytes=5-1", "bytes=0-1,3-4", "bytes=-0"]:
            response = await client.get(path + "/raw", headers={"Range": range_})
            assert response.status_code == 416 and response.json()["code"] == "invalid_range"
        parts = (await client.get(path + "/chunks")).json()["items"]
        assert parts[0]["text"] == TEXT and "text_content" not in parts[0]
        chunk_id = parts[0]["id"]
        detail = (await client.get(base + "/chunks/" + chunk_id, params={"neighbors": 5})).json()
        assert detail["chunk"]["text"] == TEXT and detail["source"]["id"] == source_id
        response = await client.patch(
            path,
            json={
                "title": "Renamed",
                "enabled": False,
                "metadata": {"a": 1},
                "refresh_policy": {"interval": 100},
            },
        )
        assert response.json()["metadata"]["a"] == 1 and not response.json()["enabled"]
        response = await client.patch(path, json={"metadata": {"b": 2}})
        assert response.json()["metadata"].items() >= {"a": 1, "b": 2}.items()
        filtered = (
            await client.get(
                base + "/sources",
                params={
                    "q": "rENAM",
                    "kind": "note",
                    "enabled": "false",
                    "provenance": "original",
                    "status": "ready",
                },
            )
        ).json()
        assert [s["id"] for s in filtered["items"]] == [source_id]
        page = (await client.get(base + "/sources", params={"limit": 1})).json()
        next_page = (
            await client.get(base + "/sources", params={"limit": 1, "cursor": page["next_cursor"]})
        ).json()
        assert page["items"][0]["id"] > next_page["items"][0]["id"]
        for number in [2, 3]:
            response = await client.put(
                path + "/text",
                json={"text": TEXT + f"\nVersion {number}", "title": f"Version {number}"},
            )
            assert response.status_code == 202
            await work(db)
        versions = (await client.get(path + "/versions")).json()["items"]
        assert [v["version"] for v in versions] == [3, 2, 1] and versions[0]["is_current"]
        assert (await client.get(path + "/content", params={"version": 1})).json()["text"] == TEXT
        assert (await client.get(base + "/chunks/" + chunk_id)).status_code == 404
        assert (await client.post(path + "/refresh")).status_code == 202
        await work(db)
        assert (await client.get(path)).json()["current_version"] == 3
        await client.patch(path, json={"metadata": {"managed_by": "joplin"}})
        response = await client.put(path + "/text", json={"text": "no"})
        assert response.status_code == 409 and response.json()["code"] == "source_managed"
        response = await client.post(
            base + "/sources/upload",
            files={"file": ("../../文件.pdf", documents()["paper.pdf"], "text/plain")},
            data={"title": "PDF"},
        )
        assert response.status_code == 202, response.text
        pdfpath = base + "/sources/" + response.json()["source"]["id"]
        await work(db)
        assert (await client.get(pdfpath)).json()["media_type"] == "application/pdf"
        raw = await client.get(pdfpath + "/raw")
        assert (
            raw.content == documents()["paper.pdf"]
            and "../" not in raw.headers["content-disposition"]
        )
        response = await client.put(pdfpath + "/text", json={"text": "no"})
        assert response.status_code == 409
        monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "0.001")
        response = await client.post(
            base + "/sources/upload", files={"file": ("large.txt", b"x" * 2048)}
        )
        assert (
            response.status_code == 413
            and response.headers["content-type"] == "application/problem+json"
        )
        for response in [
            await client.post(base + "/sources/upload", data={"title": "no file"}),
            await client.post(base + "/sources", json={"kind": "note"}),
            await client.get(path + "/content", params={"end": 999999}),
            await client.get(base + "/sources", params={"cursor": "bad"}),
            await client.get(base + "/chunks/" + chunk_id, params={"neighbors": 6}),
        ]:
            assert response.status_code == 422 and "code" in response.json(), response.text
        assert (await client.delete(path)).status_code == 204
        assert (await client.get(path)).status_code == 404
        assert (await client.delete(path, params={"purge": "true"})).status_code == 204
        assert (await client.get(base + "/chunks/" + chunk_id)).status_code == 404
        assert (await client.get(base + "/sources/missing")).json()["code"] == "not_found"
        spec = app.openapi()
        assert "/api/v1/notebooks/{nb}/sources/upload" in spec["paths"]
        # Reader tokens cannot write any source endpoint.
        async with db.connection() as conn, transaction(conn):
            token = await tokens.create(conn, TokenCreate(name="read only"))
        db.registry.settings.auth_disabled = False
        client.headers["Authorization"] = "Bearer " + token.token
        assert (await client.get(base + "/sources")).status_code == 200
        assert (
            await client.post(base + "/sources", json={"kind": "note", "text": "no"})
        ).status_code == 403
    await app.state.token_usage.close()


async def test_refresh_unchanged_changed_and_duplicates(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    body = [b"<article><h1>Report</h1><p>First evidence.</p></article>"]
    async with http_peer(lambda *_: (200, {"Content-Type": "text/html"}, body[0])) as base:
        async with db.connection() as conn, transaction(conn):
            result = await service.create(conn, SourceCreate(kind="url", origin_uri=base))
            duplicate = await service.create(
                conn, SourceCreate(kind="url", origin_uri=base + "/#fragment")
            )
            assert duplicate["duplicate"]
        source_id = result["source"]["id"]
        await work(db)
        async with db.connection() as conn, transaction(conn):
            before = await ingestion.detail(conn, source_id)
            await service.refresh(conn, source_id)
        await work(db)
        async with db.connection() as conn, transaction(conn):
            after = await ingestion.detail(conn, source_id)
            assert (
                after["current_version"] == 1
                and after["last_checked_at"] >= before["last_checked_at"]
            )
            assert after["last_changed_at"] == before["last_changed_at"]
            body[0] = b"<article><h1>Report</h1><p>Changed evidence.</p></article>"
            await service.refresh(conn, source_id)
        await work(db)
        async with db.connection() as conn:
            assert (await ingestion.detail(conn, source_id))["current_version"] == 2
            assert "Changed evidence" in (await ingestion.version(conn, source_id))["text_content"]


async def test_overlapping_requests_newest_wins(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.connection() as conn, transaction(conn):
        result = await service.create(conn, SourceCreate(kind="note"), b"Old evidence")
    source_id = result["source"]["id"]
    old = await claimed(db)
    entered, release = asyncio.Event(), asyncio.Event()
    original = FakeEmbedder.embed_documents

    async def slow(self, texts):
        if "Old evidence" in " ".join(texts):
            entered.set()
            await release.wait()
        return await original(self, texts)

    monkeypatch.setattr(FakeEmbedder, "embed_documents", slow)
    task = asyncio.create_task(finish(old))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        async with db.connection() as conn, transaction(conn):
            await service.edit(conn, source_id, "Newest evidence😀𠮷", None, None)
        new = await claimed(db)
        assert (await finish(new))["version"] == 1
        release.set()
        assert (await asyncio.wait_for(task, 3))["superseded"]
        async with db.connection() as conn:
            assert (await ingestion.version(conn, source_id))[
                "text_content"
            ] == "Newest evidence😀𠮷"
            assert (await ingestion.detail(conn, source_id))["status"] == "ready"
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_failed_and_purge_shared_blob(db: Sandbox) -> None:
    data = b"\x89PNG\r\nmy image"
    async with db.connection() as conn, transaction(conn):
        a = await service.create(conn, SourceCreate(kind="file"), data)
        b = await service.create(conn, SourceCreate(kind="file", provenance="derived"), data)
    first, second = a["source"]["id"], b["source"]["id"]
    ctx = await claimed(db)
    with pytest.raises(ValueError, match="image understanding"):
        await ingest(ctx, ctx.job.payload)
    async with db.connection() as conn, transaction(conn):
        assert (await ingestion.detail(conn, first))["status"] == "failed"
        raw = await ingestion.raw_info(conn, first, None)
        assert await blobs.get(conn, raw["raw_sha256"]) == data
        await ingestion.delete(conn, first, True)
        assert await blobs.exists(conn, raw["raw_sha256"])
        await ingestion.delete(conn, second, True)
        assert not await blobs.exists(conn, raw["raw_sha256"])
        assert not await one(conn, "select * from source_ingest_requests")


async def test_reembedding_resume(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_EMBEDDING_BATCH_SIZE", "2")
    async with db.connection() as conn, transaction(conn):
        await service.create(conn, SourceCreate(kind="note"), (TEXT * 80).encode())
    await work(db)
    async with db.connection() as conn, transaction(conn):
        old = await vectors.active(conn)
        await jobs.enqueue(
            conn, "notebook.reembed", {"embedding": "fake"}, dedupe_key="notebook.reembed"
        )
    ctx = await claimed(db, "notebook.reembed")
    original = FakeEmbedder.embed_documents
    calls = 0

    async def interrupted(self, texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient test interruption")
        return await original(self, texts)

    monkeypatch.setattr(FakeEmbedder, "embed_documents", interrupted)
    with pytest.raises(RuntimeError, match="interruption"):
        await reembed(ctx, ctx.job.payload)
    async with db.connection() as conn, transaction(conn):
        assert (await vectors.active(conn)).id == old.id
        assert len(await vectors.list_sets(conn)) == 2
        await jobs.fail(conn, ctx.job, "retry", backoff_seconds=0)
    monkeypatch.setattr(FakeEmbedder, "embed_documents", original)
    ctx = await claimed(db, "notebook.reembed")
    result = await finish(ctx, reembed)
    async with db.connection() as conn:
        assert len(await vectors.list_sets(conn)) == 1
        assert (await vectors.active(conn)).id == result["embedding_set_id"] != old.id
        assert not await ingestion.missing_embeddings(conn, result["embedding_set_id"])
    assert await (await for_notebook(db.registry, db.slug)).embed_query("evidence")


async def test_cli_sources(db: Sandbox, tmp_path: Path) -> None:
    directory = tmp_path / "documents"
    directory.mkdir()
    (directory / "note.md").write_text(TEXT)
    worker = Worker(db.registry)
    db.registry.settings.worker_poll_seconds = 0.05
    db.registry.settings.worker_idle_seconds = 0.1
    task = asyncio.create_task(worker.run())
    try:
        added = await asyncio.wait_for(
            invoke(
                db,
                "source",
                "add",
                "test",
                str(directory),
                "--kind",
                "note",
                "--title",
                "CLI source",
                "--wait",
            ),
            30,
        )
        source_id = added[0]["source"]["id"]
        assert added[0]["source"]["status"] == "ready"
        assert (await invoke(db, "source", "list", "test"))["items"][0]["id"] == source_id
        assert (await invoke(db, "source", "show", "test", source_id))["title"] == "CLI source"
        assert (await invoke(db, "source", "text", "test", source_id))["text"] == TEXT
        edited = await invoke(
            db, "source", "text", "test", source_id, "--text", "Edited😀𠮷", "--wait"
        )
        assert edited["job"]["state"] == "succeeded"
        assert (await invoke(db, "source", "refresh", "test", source_id, "--wait"))[
            "state"
        ] == "succeeded"
        assert (await invoke(db, "db", "reembed", "test", "--embedding", "fake"))[
            "kind"
        ] == "notebook.reembed"
        assert (await invoke(db, "source", "rm", "test", source_id, "--purge", "--yes"))["purged"]
    finally:
        worker.stop()
        await asyncio.wait_for(task, 10)


async def test_cli_source_wait_exits_nonzero_on_failed_or_cancelled_job(
    db: Sandbox, tmp_path: Path
) -> None:
    import os
    import sys

    async def run_cli(*args: str) -> tuple[int, str, str]:
        env = {**os.environ, "GLM_DATABASES_FILE": str(db.path)}
        process = await asyncio.create_subprocess_exec(
            str(Path(sys.executable).with_name("glm")),
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode is not None
        return process.returncode, stdout.decode(), stderr.decode()

    async def settle_next_job(kind: str, *, mode: str, detail: str = "") -> asyncio.Task[str]:
        async def _worker() -> str:
            for _ in range(200):
                async with db.connection() as conn, transaction(conn):
                    claimed_job = await jobs.claim(conn, "test-worker", 60, kinds={kind})
                    if claimed_job is not None:
                        if mode == "cancel":
                            await jobs.cancel(conn, claimed_job.id)
                        else:
                            claimed_job.max_attempts = claimed_job.attempts
                            await jobs.fail(conn, claimed_job, detail)
                        return claimed_job.id
                await asyncio.sleep(0.05)
            raise AssertionError(f"Timed out waiting for {kind} job")

        return asyncio.create_task(_worker())

    note_file = tmp_path / "fail.md"
    note_file.write_text(TEXT)

    settler = await settle_next_job("source.ingest", mode="fail", detail="synthetic add failure")
    code, stdout, stderr = await asyncio.wait_for(
        run_cli("source", "add", "test", str(note_file), "--kind", "note", "--wait"), 30
    )
    job_id = await asyncio.wait_for(settler, 5)
    assert code != 0, (stdout, stderr)
    assert "job_failed" in stderr and "synthetic add failure" in stderr and job_id in stderr

    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn, SourceCreate(kind="note", title="Valid"), b"# Valid\n\nBody text."
        )
        source_id = created["source"]["id"]
    await work(db)

    settler = await settle_next_job("source.ingest", mode="fail", detail="synthetic text failure")
    code, stdout, stderr = await asyncio.wait_for(
        run_cli("source", "text", "test", source_id, "--text", "Updated text", "--wait"), 30
    )
    job_id = await asyncio.wait_for(settler, 5)
    assert code != 0, (stdout, stderr)
    assert "job_failed" in stderr and "synthetic text failure" in stderr and job_id in stderr

    settler = await settle_next_job("source.ingest", mode="cancel")
    code, stdout, stderr = await asyncio.wait_for(
        run_cli("source", "refresh", "test", source_id, "--wait"), 30
    )
    job_id = await asyncio.wait_for(settler, 5)
    assert code != 0, (stdout, stderr)
    assert "job_cancelled" in stderr and "cancelled" in stderr and job_id in stderr

    settler = await settle_next_job(
        "source.ingest", mode="fail", detail="synthetic reprocess failure"
    )
    code, stdout, stderr = await asyncio.wait_for(
        run_cli("source", "reprocess", "test", source_id, "--wait"), 30
    )
    job_id = await asyncio.wait_for(settler, 5)
    assert code != 0, (stdout, stderr)
    assert "job_failed" in stderr and "synthetic reprocess failure" in stderr and job_id in stderr

    async with db.connection() as conn, transaction(conn):
        maint_job = await jobs.enqueue(
            conn,
            "ingest.maintain",
            {"keep_days": "invalid"},
            max_attempts=1,
            dedupe_key=service.maintain_dedupe_key(),
            created_by="user:cli",
        )
    code, stdout, stderr = await asyncio.wait_for(run_cli("source", "maintain", "test"), 30)
    assert code != 0, (stdout, stderr)
    assert "job_failed" in stderr and "invalid" in stderr and maint_job.id in stderr


@pytest.mark.onnx
async def test_real_ingest_and_maximum_chunk_tail(raw_db: Sandbox) -> None:
    from glm.embed import estimate_tokens
    from glm.ingest.chunk import chunk_text, embedding_text

    await lifecycle.initialize(raw_db.registry, raw_db.slug, "Ingestion ONNX", "oracle_onnx")
    embedder = await for_notebook(raw_db.registry, raw_db.slug)
    corpora = [
        "研究人員使用資料庫整理科學證據，並且比較不同的結果。",
        "The researcher studies database systems and scientific evidence. ",
        "研究資料庫 database systems support scientific research。 ",
    ]
    for unit in corpora:
        chunks_ = chunk_text(unit * 120, "Research", max_input_tokens=embedder.max_input_tokens)
        prepared = [embedding_text(c.text_content, "Research", c.heading_path) for c in chunks_]
        maximum = max(prepared, key=lambda text: estimate_tokens("passage: " + text))
        assert 260 < estimate_tokens("passage: " + maximum) <= embedder.max_input_tokens
        result = await embedder.embed_documents(
            [maximum, maximum + "\nTelescopes observe galaxies. 望遠鏡觀察星系。"]
        )
        assert not any(result.truncation_flags)
        assert max(abs(x - y) for x, y in zip(*result, strict=True)) > 1e-6
        print("TAIL", estimate_tokens("passage: " + maximum), len(maximum), "influences vector")
    root = (await asyncio.to_thread(Path(__file__).resolve)).parents[2]
    corpus = root / "docs/api/mcp.md"
    table_chunks = chunk_text(await asyncio.to_thread(corpus.read_text), corpus.name)
    inputs = [embedding_text(c.text_content, corpus.name, c.heading_path) for c in table_chunks]
    largest = max(inputs, key=lambda t: estimate_tokens("passage: " + t))
    assert 300 < estimate_tokens("passage: " + largest) <= 512
    probe = await embedder.embed_documents([largest, largest + "\n新證據。"])
    assert not any(probe.truncation_flags)
    assert max(abs(x - y) for x, y in zip(*probe, strict=True)) > 1e-6
    print("TABLE_ROW_TAIL", estimate_tokens("passage: " + largest), "influences vector")
    async with raw_db.connection() as conn, transaction(conn):
        for text in [
            "A database stores information using tables, indexes, and transactions.",
            "Baking bread requires flour, water, yeast, and heat.",
            "台灣的首都是臺北，這是一個充滿活力的城市。",
        ]:
            await service.create(conn, SourceCreate(kind="text"), text.encode())
    await work(raw_db)
    query = await embedder.embed_query("資料庫如何儲存資訊？")
    async with raw_db.connection() as conn:
        hit = (await vectors.nearest(conn, query, 1))[0]
        assert "database" in hit.chunk.text_content
        assert hit.chunk.char_end == len(hit.chunk.text_content)
        results = await jobs.list_jobs(conn)
        assert all(job.state == "succeeded" for job in results.items), results
        print("INGEST", json.dumps([j.result for j in results.items]))
    async with raw_db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "notebook.reembed", {"embedding": "oracle_onnx"})
    rebuilt = await finish(await claimed(raw_db, "notebook.reembed"), reembed)
    embedder = await for_notebook(raw_db.registry, raw_db.slug)
    query = await embedder.embed_query("資料庫如何儲存資訊？")
    async with raw_db.connection() as conn:
        assert (await vectors.active(conn)).id == rebuilt["embedding_set_id"]
        assert "database" in (await vectors.nearest(conn, query, 1))[0].chunk.text_content


async def test_duplicate_current_content_gateway_and_concurrency(db: Sandbox) -> None:
    from glm.store import sources

    async def add():
        async with db.connection() as conn, transaction(conn):
            return await service.create(conn, SourceCreate(kind="note"), b"identical content")

    first, second = await asyncio.gather(add(), add())
    assert sorted([first["duplicate"], second["duplicate"]]) == [False, True]
    assert first["source"]["id"] == second["source"]["id"]
    source_id = first["source"]["id"]
    async with db.connection() as conn, transaction(conn):
        await service.edit(conn, source_id, "changed content", None, None)
        old = await service.create(conn, SourceCreate(kind="note"), b"identical content")
        new = await service.create(conn, SourceCreate(kind="note"), b"changed content")
        assert not old["duplicate"] and new["duplicate"]
        assert new["source"]["id"] == source_id
        blob = await blobs.put(conn, b"gateway bytes", "text/markdown")
        external = await sources.create(conn, SourceCreate(kind="note"))
        await jobs.enqueue(
            conn,
            "source.ingest",
            {
                "source_id": external.id,
                "raw_sha256": blob.sha256,
                "media_type": "text/markdown",
                "reason": "create",
            },
            dedupe_key=f"source.ingest:{external.id}:{blob.sha256}",
        )
        duplicate = await service.create(conn, SourceCreate(kind="note"), b"gateway bytes")
        assert duplicate["duplicate"] and duplicate["source"]["id"] == external.id


async def test_large_unicode_content_and_chunk_pagination(db: Sandbox) -> None:
    from glm.dto import ChunkInput
    from glm.store import sources

    text = "臺灣😀𠮷" * 50001
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="text"))
        await sources.add_version(
            conn,
            source.id,
            text,
            [
                ChunkInput(
                    text_content=text[i : i + 400], char_start=i, char_end=min(len(text), i + 400)
                )
                for i in range(0, len(text), 400)
            ],
        )
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/api/v1/notebooks/test/sources/{source.id}"
        first = (await client.get(path + "/content")).json()
        assert first["end"] == 200000 and first["text"] == text[:200000]
        tail = (await client.get(path + "/content", params={"start": 200000})).json()
        assert tail["text"] == "臺灣😀𠮷"
        astral = (await client.get(path + "/content", params={"start": 2, "end": 4})).json()
        assert astral["text"] == "😀𠮷"
        page = (await client.get(path + "/chunks", params={"limit": 2})).json()
        next_page = (
            await client.get(path + "/chunks", params={"limit": 2, "cursor": page["next_cursor"]})
        ).json()
        assert [c["ordinal"] for c in next_page["items"]] == [2, 3]
        chunk = next_page["items"][0]
        adjacent = (
            await client.get(
                "/api/v1/notebooks/test/chunks/" + chunk["id"], params={"neighbors": 2}
            )
        ).json()
        assert [c["ordinal"] for c in adjacent["before"]] == [0, 1]
        assert [c["ordinal"] for c in adjacent["after"]] == [3, 4]


async def test_audio_ingest_preserves_original_transcript(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with http_peer(
        lambda *_: (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"segments": [{"text": "臺灣😀𠮷", "start": 0, "end": 1}]}).encode(),
        )
    ) as base:
        monkeypatch.setenv("GLM_TRANSCRIPTION_BASE_URL", base + "/v1")
        monkeypatch.setenv("GLM_TRANSCRIPTION_MODEL", "local-test")
        async with db.connection() as conn, transaction(conn):
            result = await service.create(
                conn, SourceCreate(kind="file", title="Audio"), b"RIFF0000WAVE"
            )
        await work(db)
        async with db.connection() as conn:
            source = await ingestion.detail(conn, result["source"]["id"])
            assert source["status"] == "ready" and source["provenance"] == "original"
            assert source["metadata"]["extraction"] == {"method": "asr", "model": "local-test"}
            assert source["metadata"]["han_ratio"] == 1.0
            version = await ingestion.version(conn, source["id"])
            assert version["text_content"] == "臺灣😀𠮷"
            assert version["structure"]["segments"][0]["char_end"] == 4


async def test_source_purge_asks_for_the_title_before_deleting(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--purge` shows the source title and does not delete until the operator confirms."""
    from typer.testing import CliRunner

    from glm.cli.commands import source as source_cli
    from glm.cli.main import app as cli_app
    from glm.store import sources as source_store

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))

    async def make(title: str) -> str:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn, SourceCreate(kind="note", title=title), f"# {title}\n".encode()
            )
        return created["source"]["id"]

    async def row(source_id: str):
        async with db.connection() as conn:
            return await source_store.get(conn, source_id, include_deleted=True)

    runner = CliRunner()
    title = "Purge me please"
    source_id = await make(title)
    refused = await asyncio.to_thread(
        runner.invoke, cli_app, ["source", "rm", "test", source_id, "--purge"]
    )
    assert title in (refused.stdout + refused.stderr)
    assert refused.exit_code != 0, refused.stdout
    kept = await row(source_id)
    assert kept is not None and kept.deleted_at is None

    monkeypatch.setattr(source_cli, "_interactive", lambda: True)
    declined = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["source", "rm", "test", source_id, "--purge"],
        input="n\n",
    )
    assert title in (declined.output or "")
    assert declined.exit_code != 0
    kept = await row(source_id)
    assert kept is not None and kept.deleted_at is None

    accepted = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["source", "rm", "test", source_id, "--purge"],
        input="y\n",
    )
    assert accepted.exit_code == 0, accepted.output
    assert await row(source_id) is None

    scripted = await make("Scripted purge")
    monkeypatch.setattr(source_cli, "_interactive", lambda: False)
    confirmed = await asyncio.to_thread(
        runner.invoke, cli_app, ["source", "rm", "test", scripted, "--purge", "--yes"]
    )
    assert confirmed.exit_code == 0, confirmed.output
    assert await row(scripted) is None

    soft = await make("Soft delete keeps history")
    removed = await asyncio.to_thread(runner.invoke, cli_app, ["source", "rm", "test", soft])
    assert removed.exit_code == 0, removed.output
    kept = await row(soft)
    assert kept is not None and kept.deleted_at is not None
