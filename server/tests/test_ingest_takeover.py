"""Take-over regressions against real Oracle, plus reproducible round-trip measurements."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox, present
from test_ingest_pipeline import claimed, finish, work
from test_ingest_review3 import _make_scanned_pdf

from glm.db.session import SafeCursor
from glm.db.sql import execute, executemany, transaction
from glm.dto import ChunkInput, SourceCreate, SourcePatch, new_id
from glm.embed import estimate_tokens
from glm.ingest import service
from glm.ingest.chunk import embedding_text
from glm.ingest.pdf import join_lines
from glm.jobs.handlers.ingest import ingest
from glm.jobs.handlers.maintain import maintain
from glm.llm.base import ModelError
from glm.llm.fake import FakeModel
from glm.store import blobs, ingestion, jobs, sources


async def test_statement_measurements(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note"))
        await executemany(
            conn,
            "insert into sources(id,kind) values(:id,'url')",
            [{"id": new_id()} for _ in range(999)],
        )
        job = await service.enqueue_maintain(conn)
    ctx = await claimed(db, "ingest.maintain")
    counts: list[str] = []
    original_execute, original_many = SafeCursor.execute, SafeCursor.executemany

    async def counted(self: Any, statement: str, *args: Any, **kwargs: Any) -> Any:
        counts.append(statement)
        return await original_execute(self, statement, *args, **kwargs)

    async def counted_many(self: Any, statement: str, *args: Any, **kwargs: Any) -> Any:
        counts.append(statement)
        return await original_many(self, statement, *args, **kwargs)

    monkeypatch.setattr(SafeCursor, "execute", counted)
    monkeypatch.setattr(SafeCursor, "executemany", counted_many)
    passages = [
        ChunkInput(text_content="測試😀𠮷\n", char_start=i * 5, char_end=(i + 1) * 5)
        for i in range(300)
    ]
    started = time.perf_counter()
    async with db.connection() as conn, transaction(conn):
        await sources.add_version(
            conn,
            source.id,
            "測試😀𠮷\n" * 300,
            passages,
            embeddings=[[1.0] + [0.0] * 383 for _ in passages],
        )
    write = {"statements": len(counts), "seconds": time.perf_counter() - started}
    counts.clear()
    started = time.perf_counter()
    await finish(ctx, maintain)
    idle = {"statements": len(counts), "seconds": time.perf_counter() - started}
    assert job.id == ctx.job.id
    print("MEASURE " + json.dumps({"write_300": write, "idle_1000": idle}))


async def test_explicit_title_equal_to_document_stays_given(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn, SourceCreate(kind="note", title="原始標題"), "# 原始標題\n\n證據😀𠮷。".encode()
        )
    await work(db)
    sid = created["source"]["id"]
    async with db.connection() as conn, transaction(conn):
        assert present(await sources.get(conn, sid)).metadata["title_origin"] == "given"
        version = await ingestion.version(conn, sid)
        assert version["structure"]["extraction"]["method"] == "text_extraction"
        await service.edit(conn, sid, "# 新標題\n\n新證據。", None, None)
    await work(db)
    async with db.connection() as conn, transaction(conn):
        assert present(await sources.get(conn, sid)).title == "原始標題"
        await sources.update(conn, sid, SourcePatch(title=" 生產者  的標題 "))
        await service.reprocess(conn, sid)
    await work(db)
    async with db.connection() as conn:
        assert present(await sources.get(conn, sid)).title == " 生產者  的標題 "


async def test_retention_waits_after_supersession_and_keeps_digest(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        s = await sources.create(conn, SourceCreate(kind="url", origin_uri="https://example.com"))
        raw = await blobs.put(conn, b"old raw")
        await sources.add_version(conn, s.id, "舊證據😀𠮷", [], raw_sha256=raw.sha256)
        await execute(conn, "update source_versions set created_at=systimestamp-interval '90' day")
        await sources.add_version(conn, s.id, "new evidence", [])
        result = await ingestion.maintain_originals_batch(conn, 30)
        assert result["versions_released"] == 0
        await execute(
            conn,
            "update source_versions set created_at=systimestamp-interval '40' day where version=2",
        )
        result = await ingestion.maintain_originals_batch(conn, 30)
        assert result["versions_released"] == 1
        old = await ingestion.version(conn, s.id, 1)
        assert old["text_content"] == "舊證據😀𠮷"
        assert old["raw_content_sha256"] == raw.sha256
        with pytest.raises(ingestion.RawReleased):
            await ingestion.raw_info(conn, s.id, 1)


async def test_producer_title_update_respects_metadata_replacement(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="note", metadata={"old_ocr_payload": "removed by producer"})
        )
        updated = await sources.update(
            conn, source.id, SourcePatch(title="生產者標題", metadata={"managed_by": "joplin"})
        )
        assert updated.metadata == {"managed_by": "joplin", "title_origin": "given"}
        with pytest.raises(ValueError, match="metadata cannot be null"):
            await sources.update(conn, source.id, SourcePatch(title="另一標題", metadata=None))


def test_conservative_hyphens_and_wrapped_email() -> None:
    assert join_lines("cost-", "effective") == "cost-effective"
    assert join_lines("implemen-", "tation") == "implemen-tation"
    assert join_lines("implemen\u00ad", "tation") == "implementation"
    assert (
        join_lines("Contact person@research.", "example.tw for details")
        == "Contact person@research.example.tw for details"
    )


def test_multiple_rows_cannot_overflow_with_header() -> None:
    body = ("| " + "資料" * 180 + " |\n") * 2
    header = "| " + "中文欄名" * 30 + " |\n| --- |"
    # An external caller/reembed can supply an existing large passage.
    assert estimate_tokens("passage: " + body) < 512
    value = embedding_text(body, None, None, header)
    assert body in value
    assert estimate_tokens("passage: " + value) <= 512


def test_pdf_geometry_skips_excluded_glyphs(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas

    from glm.ingest.pdf import extract_page_lines

    pdfmetrics.registerFont(
        TTFont("TakeoverFont", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    )
    stream = io.BytesIO()
    page = Canvas(stream)
    page.setFont("TakeoverFont", 12)
    page.drawString(40, 760, "ABC𠮷DEF")  # a missing glyph is excluded from bounded text
    page.drawString(40, 740, "Line two with preserved text")
    page.save()
    get_box = pdfium.PdfTextPage.get_charbox

    def checked_box(tp: Any, index: int, **kw: Any) -> Any:
        assert raw.FPDFText_GetUnicode(tp, index) != 0, "geometry selected an excluded glyph"
        return get_box(tp, index, **kw)

    monkeypatch.setattr(pdfium.PdfTextPage, "get_charbox", checked_box)
    with pdfium.PdfDocument(stream.getvalue()) as document:
        p = document[0]
        try:
            tp = p.get_textpage()
            try:
                assert "Line two with preserved text" in extract_page_lines(p, tp)
            finally:
                tp.close()
        finally:
            p.close()


async def test_ocr_retry_reuses_completed_pages(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "models.toml"
    config.write_text(
        '[profiles.vision]\nprovider="fake"\nmodel="reader"\nvision=true\n'
        '[defaults]\nchat="vision"\nfast="vision"\nvision="vision"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(config))
    monkeypatch.setenv("GLM_OCR_MAX_RETRIES", "0")
    original_read = FakeModel.read_images

    async def no_session(self: Any, *args: Any, **kwargs: Any) -> str:
        assert (await db.registry.pool(db.slug)).busy == 0
        return await original_read(self, *args, **kwargs)

    monkeypatch.setattr(FakeModel, "read_images", no_session)
    data = await asyncio.to_thread(_make_scanned_pdf, 2, 71)
    FakeModel.reset_vision(["第一頁證據😀𠮷", ModelError("model_api_error", "page 2 failed")])
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn, SourceCreate(kind="file", media_type="application/pdf"), data
        )
    ctx = await claimed(db)
    with pytest.raises(Exception, match="page 2"):
        await ingest(ctx, ctx.job.payload)
    async with db.connection() as conn, transaction(conn):
        await jobs.fail(conn, ctx.job, "page 2 failed", backoff_seconds=0)
    FakeModel.reset_vision(["第二頁證據"])
    ctx = await claimed(db)
    await finish(ctx, ingest)
    assert len(FakeModel.vision_calls) == 1
    async with db.connection() as conn:
        v = await ingestion.version(conn, created["source"]["id"])
        assert "第一頁證據😀𠮷" in v["text_content"]
        assert v["structure"]["extraction"]["page_methods"]["1"]["model"] == "reader"


async def test_maintenance_releases_unchanged_fetch_requests_and_is_read_only(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="url", origin_uri="https://example.test", media_type="text/plain"),
            b"same text",
        )
    await work(db)
    sid = created["source"]["id"]
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, b"same text\n", "text/plain")
        await service.enqueue(conn, sid, blob.sha256, "text/plain", "refresh")
    await work(db)
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update jobs set finished_at=systimestamp-interval '40' day where kind='source.ingest'",
        )
    async with db.connection() as conn:
        preview = await ingestion.maintain_dry_run(conn, 30)
        assert preview["originals"] == {"rows": 1, "bytes": len(b"same text\n")}
        assert not conn.transaction_in_progress
        assert await blobs.get(conn, blob.sha256) == b"same text\n"
    async with db.connection() as conn, transaction(conn):
        result = await ingestion.maintain_originals_batch(conn, 30)
        assert result["originals_rows"] == 1
        assert await blobs.get(conn, blob.sha256) is None
        assert (await ingestion.version(conn, sid))["text_content"] == "same text"


async def test_upgrade_existing_versions_and_citation(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.answer.types import Citation, ModelRef
    from glm.db import migrations
    from glm.db.lifecycle import initialize
    from glm.db.sql import one
    from glm.store import chat, chunks

    discover = migrations.discover
    with monkeypatch.context() as patch:
        patch.setattr(
            migrations,
            "discover",
            lambda directory=None: [m for m in discover(directory) if not 12 <= m.version <= 19],
        )
        await initialize(raw_db.registry, raw_db.slug, "Upgrade", "fake")
    text = "證據😀𠮷：歷史原文。"
    async with raw_db.connection() as conn, transaction(conn):
        # Seed the historical schema directly: current source reads require migration 015.
        source_id = new_id()
        await execute(
            conn,
            "insert into sources(id,kind,origin_uri) values(:id,'url',:origin)",
            {"id": source_id, "origin": "https://example.test/upgrade"},
        )
        blob = await blobs.put(conn, text.encode())
        # These are the columns and historical index rows written by main before 012.
        import hashlib

        for version in (1, 2):
            await execute(
                conn,
                """insert into source_versions(source_id,version,content_sha256,
                raw_sha256,text_content,char_count,created_at) values(:s,:v,:h,:r,:t,:n,
                systimestamp-interval '50' day)""",
                {
                    "s": source_id,
                    "v": version,
                    "h": hashlib.sha256(text.encode()).hexdigest(),
                    "r": blob.sha256,
                    "t": text,
                    "n": len(text),
                },
            )
        await execute(conn, "update sources set current_version=2 where id=:s", {"s": source_id})
        cid = new_id()
        await execute(
            conn,
            """insert into chunks(id,source_id,version,ordinal,is_current,
            text_content,char_start,char_end)
            values(:id,:s,1,0,0,:t,0,:n)""",
            {"id": cid, "s": source_id, "t": text, "n": len(text)},
        )
        thread = await chat.create_thread(conn, "Historical citation")
        _, message = await chat.start_exchange(
            conn, thread.id, "Question", ModelRef(profile="fake", provider="fake", model="fake")
        )
        citation = Citation(
            marker=1,
            chunk_id=cid,
            source_id=source_id,
            source_title=None,
            source_kind="url",
            provenance="original",
            version=1,
            char_start=2,
            char_end=4,
            quote="😀𠮷",
            page_from=None,
            page_to=None,
            heading_path=None,
        )
        message.status, message.citations = "completed", [citation]
        await chat.finish(conn, message, {})
    async with raw_db.connection() as conn:
        applied = await migrations.migrate(conn)
        assert {12, 13, 14, 15, 16, 17} <= set(applied)
        assert await migrations.migrate(conn) == []
        assert await one(conn, "select id from schedules where name='ingest.maintain'")
    async with raw_db.connection() as conn, transaction(conn):
        assert (await ingestion.maintain_passages_batch(conn))["passages_rows"] == 1
        result = await ingestion.maintain_originals_batch(conn, 30)
        assert result["versions_released"] == 1
        # Same blob still backs current v2; never delete it despite releasing v1.
        assert result["originals_rows"] == 0
        assert await blobs.get(conn, blob.sha256) == text.encode()
        saved = present(await chat.get_message(conn, message.id)).citations[0]
        assert saved.available
        assert (
            await chunks.read_range(conn, source_id, 1, saved.char_start, saved.char_end) == "😀𠮷"
        )
        assert (await ingestion.version(conn, source_id, 1))["raw_content_sha256"] == blob.sha256


async def test_ocr_failure_joins_other_page_tasks() -> None:
    from glm.ingest.ocr import _read_pages
    from glm.ingest.settings import IngestSettings
    from glm.llm.base import ImageInput

    running = asyncio.Event()
    stopped = asyncio.Event()

    class Reader:
        async def read_images(
            self, prompt: str, images: list[ImageInput], options: Any, **kw: Any
        ) -> str:
            if images[0].data == b"first":
                return "page one"
            if images[0].data == b"fail":
                await running.wait()
                raise ModelError("model_api_error", "failure")
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            return ""

    with pytest.raises(Exception, match="page 2"):
        await _read_pages(
            Reader(),
            [(i + 1, ImageInput(data=d)) for i, d in enumerate([b"first", b"fail", b"wait"])],
            settings=IngestSettings(ocr_max_retries=0),
            ctx=None,
            effort=None,
        )
    assert stopped.is_set()


async def test_vision_rejects_truncated_page() -> None:
    import httpx

    from glm.llm.base import ImageInput, Options
    from glm.llm.openai_compat import OpenAICompatModel

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"choices":[{"delta":{"content":"incomplete page"},'
            '"finish_reason":"length"}]}\n\n'
            "data: [DONE]\n\n",
        )

    model = OpenAICompatModel(
        "https://example.test/v1", "reader", None, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ModelError, match="incomplete"):
        await model.read_images("transcribe", [ImageInput(b"png")], Options())
