"""Regression tests for unchanged URL refreshes preserving stored version provenance."""

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox, present
from ingest_support import http_peer
from test_ingest_pipeline import work
from test_ingest_review3 import _make_scanned_pdf

from glm.db.sql import one, transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.llm.fake import FakeModel
from glm.store import blobs, ingestion, jobs


async def test_unchanged_refresh_preserves_version_provenance_and_drops_fetched_bytes(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    config = tmp_path / "models.toml"
    config.write_text(
        '[profiles.vision]\nprovider="fake"\nmodel="reader"\nvision=true\n'
        '[defaults]\nchat="vision"\nfast="vision"\nvision="vision"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(config))

    pdf_bytes = await asyncio.to_thread(_make_scanned_pdf, 1, 77)
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    FakeModel.reset_vision(["掃描頁面唯一文字內容 😀𠮷"])

    html_bytes = (
        "<!doctype html><html><head><title>New HTML Wrapper Title</title></head>"
        "<body><p>掃描頁面唯一文字內容 😀𠮷</p></body></html>"
    ).encode()
    fetched_sha256 = hashlib.sha256(html_bytes).hexdigest()
    assert fetched_sha256 != pdf_sha256

    response_state: list[tuple[str, bytes]] = [("application/pdf", pdf_bytes)]

    def handler(*_: Any) -> tuple[int, dict[str, str], bytes]:
        media_type, body = response_state[0]
        return (200, {"Content-Type": media_type}, body)

    async with http_peer(handler) as base_url:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base_url + "/evidence"),
            )
            source_id = created["source"]["id"]
        await work(db)

        async with db.connection() as conn:
            detail_before = await ingestion.detail(conn, source_id)
            ver_before = await ingestion.version(conn, source_id, 1)
            assert detail_before["current_version"] == 1
            assert detail_before["media_type"] == "application/pdf"
            assert detail_before["metadata"]["extraction"]["method"] == "ocr"
            assert detail_before["metadata"]["response_media_type"] == "application/pdf"
            assert ver_before["raw_sha256"] == pdf_sha256
            assert ver_before["extractor"] == "pdfium-v2+ocr-v1"
            assert ver_before["structure"]["extraction"]["method"] == "ocr"

        response_state[0] = ("text/html; charset=utf-8", html_bytes)
        async with db.connection() as conn, transaction(conn):
            refresh_job = await service.refresh(conn, source_id)
        await work(db)

        async with db.connection() as conn:
            job_done = present(await jobs.get(conn, refresh_job.id))
            assert job_done.state == "succeeded"
            assert job_done.result is not None
            assert job_done.result["changed"] is False

            detail_after = await ingestion.detail(conn, source_id)
            ver_after = await ingestion.version(conn, source_id, 1)
            raw_after = await ingestion.raw_info(conn, source_id, None)

            # Stored version bytes, media type, title, and extraction record do not change,
            # and the fetched bytes are dropped.
            assert (
                detail_after["media_type"],
                detail_after["metadata"]["extraction"]["method"],
                await blobs.exists(conn, fetched_sha256),
            ) == ("application/pdf", "ocr", False)
            assert detail_after["current_version"] == 1
            assert ver_after["raw_sha256"] == pdf_sha256
            assert ver_after["raw_content_sha256"] == pdf_sha256
            assert ver_after["extractor"] == ver_before["extractor"]
            assert ver_after["structure"]["extraction"] == ver_before["structure"]["extraction"]
            assert detail_after["title"] == detail_before["title"]
            assert detail_after["metadata"]["extraction"] == detail_before["metadata"]["extraction"]
            assert detail_after["metadata"]["response_media_type"] == "application/pdf"
            assert raw_after["raw_sha256"] == pdf_sha256
            assert raw_after["raw_media_type"] == "application/pdf"

            # Refresh records only that it looked (time) and what it saw (hash of fetched bytes).
            assert detail_after["last_checked_at"] >= detail_before["last_checked_at"]
            assert detail_after["last_changed_at"] == detail_before["last_changed_at"]
            assert detail_after["metadata"]["last_checked_sha256"] == fetched_sha256
            assert job_done.result["raw_sha256"] == fetched_sha256

            req_row = await one(
                conn,
                "select raw_sha256 from source_ingest_requests where job_id=:j",
                {"j": refresh_job.id},
            )
            assert req_row is not None and req_row["raw_sha256"] is None

        changed_bytes = b"# Updated Research Note\n\nNew evidence after an unchanged check."
        changed_sha256 = hashlib.sha256(changed_bytes).hexdigest()
        assert changed_sha256 not in {pdf_sha256, fetched_sha256}
        response_state[0] = ("text/markdown; charset=utf-8", changed_bytes)
        async with db.connection() as conn, transaction(conn):
            changed_job = await service.refresh(conn, source_id)
        await work(db)

        async with db.connection() as conn:
            changed_done = present(await jobs.get(conn, changed_job.id))
            assert changed_done.state == "succeeded"
            assert changed_done.result is not None
            assert changed_done.result["changed"] is True
            assert changed_done.result["raw_sha256"] == changed_sha256

            detail_changed = await ingestion.detail(conn, source_id)
            ver_changed = await ingestion.version(conn, source_id, 2)
            assert detail_changed["current_version"] == 2
            assert detail_changed["media_type"] == "text/markdown"
            assert ver_changed["raw_sha256"] == changed_sha256
            assert detail_changed["last_checked_at"] >= detail_after["last_checked_at"]
            assert detail_changed["last_changed_at"] >= detail_after["last_changed_at"]
            assert detail_changed["metadata"]["last_checked_sha256"] == changed_sha256
