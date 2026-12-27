"""Size and scale benchmarks: 60 MB blob memory bound, 20 000 passages, and ONNX docs."""
# ruff: noqa: F811

import hashlib
import os
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from archive_support import (
    FAST,
    add_notebook,
    remove_notebook,
    target,  # noqa: F401 - fixture
)
from conftest import Sandbox

from glm.archive.export import export_file
from glm.archive.restore import restore_file, verify_file
from glm.db.lifecycle import initialize
from glm.db.sql import one, transaction
from glm.dto import ChunkInput, SourceCreate
from glm.embed import FakeEmbedder
from glm.ingest import service as ingest
from glm.jobs.worker import Worker
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import blobs, sources

pytestmark = pytest.mark.measure

REPO_DOCS = Path(__file__).resolve().parents[2] / "docs"
MD_FILES = sorted(
    (p.relative_to(REPO_DOCS.parent).as_posix(), p.read_bytes()) for p in REPO_DOCS.rglob("*.md")
)


async def test_two_hundred_megabyte_blob_memory_bound(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """Sample current RSS per phase as well as Python allocations; never build the file in RAM."""
    size_mb = 200
    block = os.urandom(1024**2)
    digest = hashlib.sha256()

    async def content() -> AsyncIterator[bytes]:
        for _ in range(size_mb):
            digest.update(block)
            yield block

    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, content(), "application/octet-stream")
        assert blob.sha256 == digest.hexdigest()

    def rss() -> int:
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")

    async def measure(label: str, operation):
        stop = threading.Event()
        baseline = rss()
        peak = baseline

        def sample() -> None:
            nonlocal peak
            while not stop.wait(0.01):
                peak = max(peak, rss())

        sampler = threading.Thread(target=sample)
        sampler.start()
        tracemalloc.start()
        started = time.monotonic()
        outcome = "ok"
        try:
            return await operation
        except BaseException as exc:
            outcome = str(exc).splitlines()[0]
            raise
        finally:
            _, heap_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            stop.set()
            sampler.join()
            print(
                "200MB_BLOB",
                {
                    "phase": label,
                    "outcome": outcome,
                    "seconds": round(time.monotonic() - started, 3),
                    "rss_baseline_mib": round(baseline / 1024**2, 2),
                    "rss_peak_mib": round(peak / 1024**2, 2),
                    "python_peak_mib": round(heap_peak / 1024**2, 2),
                },
                flush=True,
            )

    path = tmp_path / "200mb.glma"
    exported = await measure(
        "export", export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    )
    restored = await measure("import", restore_file(db.registry, target.slug, path, settings=FAST))
    assert restored["verification"]["ok"]
    print("200MB_ARCHIVE_BYTES", exported["bytes"], flush=True)


async def test_sixty_megabyte_blob_memory_bound(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = tmp_path / "spool"
    monkeypatch.setenv("GLM_SPOOL_DIR", str(spool))
    total_mb = 60
    block = b"GLM-60MB-STREAM-BLOCK-" + (b"x" * (1024 * 1024 - 22))
    assert len(block) == 1024 * 1024
    expected_hash = hashlib.sha256(block * total_mb).hexdigest()

    async def byte_stream() -> AsyncIterator[bytes]:
        for _ in range(total_mb):
            yield block

    async with db.connection() as conn, transaction(conn):
        info = await blobs.put(conn, byte_stream(), "application/octet-stream", spool_dir=spool)
        assert info.sha256 == expected_hash and info.byte_size == total_mb * 1024 * 1024
        src = await sources.create(
            conn,
            SourceCreate(
                kind="file",
                title="60MB 大型檔案.bin",
                media_type="application/octet-stream",
            ),
        )
        note_text = "60MB binary file summary 😀𠮷"
        await sources.add_version(
            conn,
            src.id,
            note_text,
            [ChunkInput(text_content=note_text, char_start=0, char_end=len(note_text))],
            raw_sha256=info.sha256,
            embeddings=await FakeEmbedder().embed_documents([note_text]),
        )

    path = tmp_path / "sixty-mb.glma"
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        exported = await export_file(db.registry, db.slug, path, settings=FAST)
        _, exp_peak = tracemalloc.get_traced_memory()

        tracemalloc.reset_peak()
        verify_file(path)
        _, ver_peak = tracemalloc.get_traced_memory()

        tracemalloc.reset_peak()
        restored = await restore_file(db.registry, "target", path, settings=FAST)
        _, res_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    peak_mb = max(exp_peak, ver_peak, res_peak) / (1024 * 1024)
    print(
        "60MB_BLOB_BENCHMARK",
        {
            "export_seconds": exported["seconds"],
            "restore_seconds": restored["seconds"]["total"],
            "archive_bytes": exported["bytes"],
            "export_peak_mb": round(exp_peak / (1024 * 1024), 2),
            "verify_peak_mb": round(ver_peak / (1024 * 1024), 2),
            "restore_peak_mb": round(res_peak / (1024 * 1024), 2),
            "max_peak_mb": round(peak_mb, 2),
            "restore_calls": restored["calls"],
        },
    )
    assert peak_mb < 100.0, f"Peak memory growth {peak_mb:.2f} MB exceeded 100 MB"
    assert restored["verification"]["ok"] is True
    async with target.connection() as conn:
        row = await one(
            conn,
            "select byte_size, dbms_lob.getlength(data) lob_len from blobs where sha256=:s",
            {"s": expected_hash},
        )
        assert row == {"byte_size": total_mb * 1024 * 1024, "lob_len": total_mb * 1024 * 1024}


async def test_twenty_thousand_passages_scale(db: Sandbox, target: Sandbox, tmp_path: Path) -> None:
    embedder = FakeEmbedder()
    doc_count = 40
    per_doc = 500
    # Pre-compute one batch of 500 vectors and reuse shifted slices to keep seeding fast
    sample_texts = [
        f"第 {i} 段科學研究與系統設計段落 😀𠮷: passage {i} discusses Oracle AI Database "
        f"flashback SCN consistency, vector search, and portable archives. "
        for i in range(per_doc)
    ]
    sample_vecs = await embedder.embed_documents(sample_texts)

    async with db.connection() as conn:
        for doc_idx in range(doc_count):
            parts = [f"[Doc {doc_idx}] " + sample_texts[i] for i in range(per_doc)]
            full_text = "".join(parts)
            chunk_list = []
            pos = 0
            for part in parts:
                chunk_list.append(
                    ChunkInput(text_content=part, char_start=pos, char_end=pos + len(part))
                )
                pos += len(part)
            async with transaction(conn):
                src = await sources.create(
                    conn, SourceCreate(kind="note", title=f"Scale Document {doc_idx:02d}")
                )
                await sources.add_version(
                    conn, src.id, full_text, chunk_list, embeddings=sample_vecs
                )

    path = tmp_path / "twenty-k.glma"
    exp_events: list[dict] = []
    exported = await export_file(
        db.registry, db.slug, path, settings=FAST, progress=exp_events.append
    )
    t0 = time.monotonic()
    manifest = verify_file(path)
    verify_seconds = round(time.monotonic() - t0, 3)

    res_events: list[dict] = []
    restored = await restore_file(
        db.registry, "target", path, settings=FAST, progress=res_events.append
    )
    assert manifest["contents"]["CHUNKS"]["rows"] == 20000
    assert restored["verification"]["ok"] is True
    assert any(e.get("phase") == "tables" for e in exp_events)
    assert any(e.get("phase") == "loading" for e in res_events)
    print(
        "20K_PASSAGES_BENCHMARK",
        {
            "passages": manifest["contents"]["CHUNKS"]["rows"],
            "archive_bytes": exported["bytes"],
            "export_seconds": exported["seconds"],
            "export_calls": exported["calls"],
            "verify_seconds": verify_seconds,
            "restore_seconds": restored["seconds"],
            "restore_calls": restored["calls"],
        },
    )


@pytest.mark.onnx
async def test_docs_onnx_round_trip(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_box, src_user = await add_notebook(db, "onnx_src", monkeypatch)
    dst_box, dst_user = await add_notebook(db, "onnx_dst", monkeypatch)
    try:
        await initialize(db.registry, "onnx_src", "Repository Docs (ONNX)", "oracle_onnx")
        await initialize(db.registry, "onnx_dst", "Restored Docs Target", "oracle_onnx")

        assert MD_FILES, "expected markdown files under docs/"

        async with src_box.connection() as conn, transaction(conn):
            for rel, raw in MD_FILES:
                await ingest.create(
                    conn,
                    SourceCreate(kind="file", title=rel, media_type="text/markdown"),
                    raw,
                )

        db.registry.settings.shutdown_grace_seconds = 300
        worker = Worker(db.registry)
        while await worker.tick():
            await worker.drain()

        path = tmp_path / "docs-onnx.glma"
        exported = await export_file(db.registry, "onnx_src", path, settings=FAST)
        t0 = time.monotonic()
        manifest = verify_file(path)
        verify_seconds = round(time.monotonic() - t0, 3)

        restored = await restore_file(db.registry, "onnx_dst", path, settings=FAST)
        print(
            "DOCS_ONNX_BENCHMARK",
            {
                "files": len(MD_FILES),
                "sources": manifest["contents"]["SOURCES"]["rows"],
                "passages": manifest["contents"]["CHUNKS"]["rows"],
                "archive_bytes": exported["bytes"],
                "export_seconds": exported["seconds"],
                "export_calls": exported["calls"],
                "verify_seconds": verify_seconds,
                "restore_seconds": restored["seconds"],
                "restore_calls": restored["calls"],
            },
        )
        assert restored["verification"]["ok"] is True
        assert restored["reembedding"] is None
        assert restored["search"]["text_index"] is True
        assert restored["search"]["vector_index"] is True

        for query in ("Oracle AI Database", "備份與還原", "Joplin WebDAV sync"):
            req_vec = SearchRequest(query=query, mode="vector", k=5)
            left_vec = await search(db.registry, "onnx_src", req_vec)
            right_vec = await search(db.registry, "onnx_dst", req_vec)
            assert [(h.chunk.id, round(h.score, 5)) for h in left_vec.hits] == [
                (h.chunk.id, round(h.score, 5)) for h in right_vec.hits
            ], (query, "vector")
            for mode in ("hybrid", "text"):
                req = SearchRequest(query=query, mode=mode, k=5)
                left = await search(db.registry, "onnx_src", req)
                right = await search(db.registry, "onnx_dst", req)
                assert left.hits and right.hits
                assert left.hits[0].chunk.id == right.hits[0].chunk.id, (query, mode)
    finally:
        await remove_notebook(db, "onnx_dst", dst_user)
        await remove_notebook(db, "onnx_src", src_user)


async def test_writer_wait_during_two_hundred_mib_export(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measure notebook row-lock acquisition, and identify any export-owned locks."""
    import asyncio

    import oracledb
    from conftest import admin_args

    from glm.db.sql import execute
    from glm.store import archive as store

    block = os.urandom(1024**2)

    async def content():
        for _ in range(200):
            yield block

    async with db.connection() as conn, transaction(conn):
        await blobs.put(conn, content(), "application/octet-stream")
    original = store.snapshot
    export_sid = None
    started = asyncio.Event()
    finished = asyncio.Event()
    waits = []
    export_notebook_locks = 0

    async def snapshot(conn, **kwargs):
        nonlocal export_sid
        sid = await one(conn, "select sys_context('USERENV','SID') sid from dual")
        assert sid
        export_sid = int(sid["sid"])
        started.set()
        return await original(conn, **kwargs)

    monkeypatch.setattr(store, "snapshot", snapshot)

    async def writer():
        await started.wait()
        async with db.connection() as conn:
            while not finished.is_set():
                before = time.monotonic()
                await execute(conn, "select id from notebook for update")
                waits.append(time.monotonic() - before)
                await conn.commit()
                await asyncio.sleep(0.02)

    async def observer():
        nonlocal export_notebook_locks
        await started.wait()
        async with oracledb.connect_async(**admin_args()) as admin:
            while not finished.is_set():
                locked = await one(
                    admin,
                    "select count(*) n from v$locked_object l join dba_objects o "
                    "on o.object_id=l.object_id where l.session_id=:sid "
                    "and o.owner=:owner and o.object_name='NOTEBOOK'",
                    {"sid": export_sid, "owner": db.config.user},
                )
                export_notebook_locks += int(locked["n"]) if locked else 0
                await asyncio.sleep(0.02)

    tasks = [asyncio.create_task(writer()), asyncio.create_task(observer())]
    before = time.monotonic()
    try:
        await export_file(db.registry, db.slug, tmp_path / "writer.glma", settings=FAST)
    finally:
        finished.set()
        await asyncio.gather(*tasks)
    print(
        "WRITER_200_MIB",
        {
            "export_seconds": round(time.monotonic() - before, 3),
            "samples": len(waits),
            "max_writer_wait_seconds": round(max(waits), 6),
            "export_notebook_locks": export_notebook_locks,
        },
        flush=True,
    )
    assert waits and export_notebook_locks == 0
    assert max(waits) < 15
