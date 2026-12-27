import io
import warnings
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox, present
from openpyxl import Workbook
from PIL import Image, ImageFile, WebPImagePlugin

import glm.ingest.extract as extraction
import glm.ingest.ocr as ocr
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.ingest.extract import ExtractionError, extract
from glm.jobs.worker import Worker
from glm.llm.fake import FakeModel
from glm.store import ingestion, jobs


def sparse_workbook(rows: int, columns: int, sheets: int = 1) -> bytes:
    book = Workbook()
    for index in range(sheets):
        sheet = book.active if index == 0 else book.create_sheet()
        assert sheet is not None
        sheet.cell(row=rows, column=columns, value="證據 | evidence")
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


@pytest.mark.parametrize(
    ("rows", "columns", "sheets", "row_limit", "column_limit", "cell_limit", "char_limit"),
    [
        (3, 2, 1, 2, 10, 100, 10000),
        (2, 3, 1, 10, 2, 100, 10000),
        (3, 3, 1, 10, 10, 8, 10000),
        (2, 2, 2, 10, 10, 7, 10000),
        (2, 2, 1, 10, 10, 100, 55),
    ],
    ids=["rows", "columns", "cells", "cells-across-sheets", "output"],
)
def test_xlsx_rejects_expanded_grid_over_limits(
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
    columns: int,
    sheets: int,
    row_limit: int,
    column_limit: int,
    cell_limit: int,
    char_limit: int,
) -> None:
    for name, value in (
        ("MAX_XLSX_ROWS", row_limit),
        ("MAX_XLSX_COLUMNS", column_limit),
        ("MAX_XLSX_CELLS", cell_limit),
        ("MAX_XLSX_CHARS", char_limit),
    ):
        monkeypatch.setattr(extraction, name, value, raising=False)
    with pytest.raises(ExtractionError, match="spreadsheet_limit_exceeded"):
        extract(sparse_workbook(rows, columns, sheets), "sparse.xlsx")


def test_xlsx_within_limits_keeps_sparse_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extraction, "MAX_XLSX_ROWS", 2)
    monkeypatch.setattr(extraction, "MAX_XLSX_COLUMNS", 2)
    monkeypatch.setattr(extraction, "MAX_XLSX_CELLS", 4)
    value = extract(sparse_workbook(2, 2), "sparse.xlsx")
    assert value.text == "# Sheet\n\n|  |  |\n| --- | --- |\n|  | 證據 \\| evidence |"
    assert value.structure["sheet_names"] == ["Sheet"]


def test_xlsx_counts_padding_when_dimensions_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(["first"])
    sheet.append(["a", "b", "last"])
    output = io.BytesIO()
    book.save(output)
    book.close()
    monkeypatch.setattr(extraction, "MAX_XLSX_CELLS", 5)
    with pytest.raises(ExtractionError, match="spreadsheet_limit_exceeded"):
        extract(output.getvalue(), "unsized.xlsx")


async def test_xlsx_limit_is_reported_by_ingest_job(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extraction, "MAX_XLSX_ROWS", 2, raising=False)
    async with db.connection() as conn, transaction(conn):
        created = await service.create(
            conn,
            SourceCreate(kind="file", title="sparse.xlsx"),
            sparse_workbook(3, 2),
        )
    worker = Worker(db.registry)
    assert await worker.tick() == 1
    await worker.drain()
    async with db.connection() as conn:
        source = await ingestion.detail(conn, created["source"]["id"])
        job = present(await jobs.get(conn, created["job"].id))
    assert source["status"] == "failed"
    assert "spreadsheet_limit_exceeded" in source["status_detail"]
    assert job.last_error is not None and "spreadsheet_limit_exceeded" in job.last_error


def repeated_epub(chapter: bytes, repetitions: int) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="c" href="chapter.xhtml"/></manifest><spine>'
            + '<itemref idref="c"/>' * repetitions
            + "</spine></package>",
        )
        archive.writestr("chapter.xhtml", chapter)
    return output.getvalue()


@pytest.mark.parametrize("limit", ["bytes", "text"])
def test_epub_counts_each_repeated_spine_reference(
    monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    chapter = b"<html><body><p>Evidence for research.</p></body></html>"
    byte_limit = 2 * len(chapter) if limit == "bytes" else 10000
    text_limit = 2 * len("Evidence for research.") + 2 if limit == "text" else 10000
    monkeypatch.setattr(extraction, "MAX_EPUB_CHAPTER_BYTES", byte_limit, raising=False)
    monkeypatch.setattr(extraction, "MAX_EPUB_TEXT_CHARS", text_limit, raising=False)
    reads: list[str] = []
    original_read = zipfile.ZipFile.read

    def read(archive: zipfile.ZipFile, name: str, pwd: bytes | None = None) -> bytes:
        reads.append(name)
        return original_read(archive, name, pwd)

    monkeypatch.setattr(zipfile.ZipFile, "read", read)
    with pytest.raises(ExtractionError, match="epub_limit_exceeded"):
        extract(repeated_epub(chapter, 3), "repeated.epub")
    assert reads.count("chapter.xhtml") == (2 if limit == "bytes" else 3)


def test_epub_repeated_chapters_at_limits_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    chapter = b"<html><body><p>Evidence for research.</p></body></html>"
    monkeypatch.setattr(extraction, "MAX_EPUB_CHAPTER_BYTES", 2 * len(chapter), raising=False)
    monkeypatch.setattr(
        extraction, "MAX_EPUB_TEXT_CHARS", 2 * len("Evidence for research.") + 2, raising=False
    )
    result = extract(repeated_epub(chapter, 2), "repeated.epub")
    assert result.text == "Evidence for research.\n\nEvidence for research."


def image_bytes(fmt: str, size: tuple[int, int]) -> bytes:
    output = io.BytesIO()
    with Image.new("RGB", size, "white") as image:
        image.save(output, format=fmt)
    return output.getvalue()


@pytest.mark.parametrize(
    ("fmt", "media_type"),
    [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")],
)
def test_ocr_rejects_oversized_images_before_decode(
    monkeypatch: pytest.MonkeyPatch, fmt: str, media_type: str
) -> None:
    data = image_bytes(fmt, (20, 10))
    monkeypatch.setattr(ocr, "OCR_MAX_IMAGE_PIXELS", 199, raising=False)
    decoded: list[tuple[int, int]] = []
    with Image.open(io.BytesIO(data)) as probe:
        image_class = type(probe)
    original_load = image_class.load

    def load(image: ImageFile.ImageFile) -> Any:
        decoded.append(image.size)
        return original_load(image)

    monkeypatch.setattr(image_class, "load", load)
    with pytest.raises(ExtractionError, match="image_pixel_limit_exceeded"):
        ocr.prepare_image(data, media_type)
    assert not decoded


@pytest.mark.parametrize(
    ("fmt", "media_type"),
    [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")],
)
def test_ocr_accepts_and_resizes_images_at_pixel_limit(
    monkeypatch: pytest.MonkeyPatch, fmt: str, media_type: str
) -> None:
    data = image_bytes(fmt, (20, 10))
    monkeypatch.setattr(ocr, "OCR_MAX_IMAGE_PIXELS", 200, raising=False)
    result = ocr.prepare_image(data, media_type, max_edge=10)
    assert result.media_type == media_type
    with Image.open(io.BytesIO(result.data)) as image:
        assert image.size == (10, 5)


@pytest.mark.parametrize(
    ("options", "chunk"),
    [({}, b"VP8 "), ({"lossless": True}, b"VP8L"), ({"icc_profile": b"profile"}, b"VP8X")],
)
def test_ocr_checks_webp_header_before_decoder_allocation(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], chunk: bytes
) -> None:
    output = io.BytesIO()
    with Image.new("RGB", (20, 10), "white") as image:
        image.save(output, format="WEBP", **options)
    data = output.getvalue()
    assert data[12:16] == chunk
    assert ocr.prepare_image(data, "image/webp").data == data
    monkeypatch.setattr(ocr, "OCR_MAX_IMAGE_PIXELS", 199, raising=False)
    decoder_module = WebPImagePlugin._webp
    original_decoder = decoder_module.WebPAnimDecoder
    allocations: list[bool] = []

    def decoder(raw: bytes) -> Any:
        allocations.append(True)
        return original_decoder(raw)

    monkeypatch.setattr(decoder_module, "WebPAnimDecoder", decoder)
    with pytest.raises(ExtractionError, match="image_pixel_limit_exceeded"):
        ocr.prepare_image(data, "image/webp")
    assert not allocations


def oversized_header_bytes(fmt: str, size: tuple[int, int]) -> bytes:
    width, height = size
    base = image_bytes(fmt, (1, 1))
    if fmt == "PNG":
        ihdr = b"IHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big") + base[24:29]
        crc = zlib.crc32(ihdr).to_bytes(4, "big")
        return base[:12] + ihdr + crc + base[33:]
    if fmt == "JPEG":
        marker = b"\xff\xc0\x00\x11\x08\x00\x01\x00\x01"
        replaced = b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        assert marker in base
        return base.replace(marker, replaced, 1)
    raise AssertionError(f"Unsupported format: {fmt}")


@pytest.mark.parametrize(
    ("fmt", "media_type", "filename"),
    [("PNG", "image/png", "bomb.png"), ("JPEG", "image/jpeg", "bomb.jpg")],
)
async def test_ocr_rejects_images_above_pillow_decompression_bomb_limit(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fmt: str,
    media_type: str,
    filename: str,
) -> None:
    model_file = tmp_path / "vision.toml"
    model_file.write_text(
        '[profiles.vision_fake]\nprovider = "fake"\nmodel = "vision-test"\nvision = true\n'
        '[defaults]\nvision = "vision_fake"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(model_file))
    FakeModel.reset_vision(["should not be reached"])
    try:
        bomb_data = oversized_header_bytes(fmt, (20_000, 10_000))
        with pytest.raises(ExtractionError, match="image_pixel_limit_exceeded"):
            ocr.prepare_image(bomb_data, media_type)

        warn_data = oversized_header_bytes(fmt, (10_000, 10_000))
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with pytest.raises(ExtractionError, match="image_pixel_limit_exceeded"):
                ocr.prepare_image(warn_data, media_type)

        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="file", media_type=media_type, metadata={"filename": filename}),
                bomb_data,
            )
        worker = Worker(db.registry)
        assert await worker.tick() == 1
        await worker.drain()
        async with db.connection() as conn:
            source = await ingestion.detail(conn, created["source"]["id"])
            job = present(await jobs.get(conn, created["job"].id))
        assert source["status"] == "failed"
        assert "image_pixel_limit_exceeded" in source["status_detail"]
        assert job.last_error is not None and "image_pixel_limit_exceeded" in job.last_error
        assert not FakeModel.vision_calls
    finally:
        FakeModel.reset_vision()
