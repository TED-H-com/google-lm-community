"""Byte-sniffed extraction. All structure offsets address the normalized Python string."""

import csv
import io
import json
import posixpath
import re
import unicodedata
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from threading import Lock
from typing import Any
from urllib.parse import unquote, urlsplit

import pypdfium2 as pdfium
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from pptx import Presentation
from pptx.shapes.autoshape import Shape
from pptx.shapes.graphfrm import GraphicFrame
from pypdf import PdfReader

from glm.ingest.encoding import content_type, decode_text
from glm.ingest.html import main_content
from glm.ingest.pdf import extract_page_lines, hyphen_reference
from glm.ingest.xml import parse_xml


class ExtractionError(ValueError):
    """A source cannot be extracted without a user or configuration change."""


class UnsupportedMedia(ExtractionError):
    """The detected media type has no extraction path."""


@dataclass
class Extracted:
    text: str
    structure: dict[str, Any] = field(default_factory=dict)
    extractor: str = "text-v1"
    media_type: str = "text/plain"
    metadata: dict[str, Any] = field(default_factory=dict)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = "\n".join(line.rstrip(" \t") for line in text.split("\n"))
    return re.sub(r"\n{4,}", "\n\n\n", text).strip("\n")


def units(parts: list[str], kind: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    text, mapped = "", []
    for number, part in enumerate(parts, 1):
        part = normalize(part)
        if text and part:
            text += "\n\n"
        start = len(text)
        text += part
        mapped.append({"page": number, "char_start": start, "char_end": len(text)})
    return text, {"units": mapped, "unit_kind": kind, **extra}


def decode(data: bytes, *, charset: str | None = None, html: bool = False) -> str:
    try:
        return decode_text(data, charset=charset, html=html)[0]
    except (ValueError, UnicodeError) as exc:
        raise ExtractionError(str(exc)) from exc


def archive(data: bytes) -> zipfile.ZipFile:
    z = zipfile.ZipFile(io.BytesIO(data))
    if len(z.infolist()) > 10000 or sum(i.file_size for i in z.infolist()) > 256 * 1024 * 1024:
        z.close()
        raise ExtractionError("Document archive expands beyond the 256 MB / 10000 entry limit")
    return z


TEXT_EXTENSIONS = {
    **dict.fromkeys((".md", ".markdown", ".mdown"), "text/markdown"),
    **dict.fromkeys((".html", ".htm", ".xhtml"), "text/html"),
    **dict.fromkeys(
        (
            ".txt",
            ".text",
            ".log",
            ".py",
            ".js",
            ".ts",
            ".tsx",
            ".jsx",
            ".css",
            ".sql",
            ".sh",
            ".rs",
            ".go",
            ".java",
            ".c",
            ".h",
            ".cpp",
            ".yaml",
            ".yml",
            ".toml",
        ),
        "text/plain",
    ),
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".xml": "application/xml",
}
HTML_START = re.compile(
    r"\A\ufeff?\s*(?:(?:<\?xml\b.*?\?>|<!--.*?-->)\s*)*"
    r"(?:<!doctype\s+html\b|<html\b)",
    re.I | re.S,
)


def sniff(
    data: bytes, filename: str = "", declared: str | None = None, *, charset: str | None = None
) -> str:
    declared, header_charset = content_type(declared)
    charset = charset or header_charset
    if data.lstrip().startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        with archive(data) as z:
            names = set(z.namelist())
            for name, media in (
                ("word/document.xml", "docx"),
                ("ppt/presentation.xml", "pptx"),
                ("xl/workbook.xml", "xlsx"),
            ):
                if name in names:
                    return media
            if "META-INF/container.xml" in names:
                return "application/epub+zip"
        return "application/zip"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"\x89PNG\r\n", b"GIF87a", b"GIF89a", b"II*\0", b"MM\0*")):
        return "image/png" if data.startswith(b"\x89PNG") else "image/unknown"
    if data.startswith(b"RIFF"):
        return "image/webp" if data[8:12] == b"WEBP" else "audio/wav"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf1")):
        return "audio/mpeg"
    if data[4:8] == b"ftyp" or data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/mp4"
    try:
        text = decode(data, charset=charset, html=True)
    except ExtractionError:
        return "application/octet-stream"
    if any(ord(c) < 32 and c not in "\n\r\t\f" for c in text):
        return "application/octet-stream"
    is_url = filename.startswith(("https://", "http://"))
    path = unquote(urlsplit(filename).path) if is_url else filename
    extension = TEXT_EXTENSIONS.get(PurePosixPath(path).suffix.lower())
    specific = declared not in {None, "application/octet-stream", "binary/octet-stream"}
    if is_url and specific:
        if declared == "text/plain" and extension == "text/markdown":
            return extension
        return "text/html" if declared == "application/xhtml+xml" else declared or "text/plain"
    if extension:
        return extension
    if specific:
        return "text/html" if declared == "application/xhtml+xml" else declared or "text/plain"
    if HTML_START.match(text):
        return "text/html"
    if text.lstrip().startswith("<svg"):
        return "image/svg+xml"
    try:
        json.loads(text)
        return "application/json"
    except ValueError:
        pass
    return "text/plain"


def html(data: bytes, *, charset: str | None = None) -> Extracted:
    decoded, encoding = decode_text(data, charset=charset, html=True)
    text, metadata = main_content(decoded)
    metadata["encoding"] = encoding
    return Extracted(
        normalize(text), extractor="html-v3", media_type="text/html", metadata=metadata
    )


# PDFium is not thread-safe; workers extract concurrently in threads.
PDFIUM_LOCK = Lock()


def pdf(data: bytes) -> Extracted:
    doc_title: str | None = None
    reference = hyphen_reference(data)
    try:
        # PDFium objects wrap native allocations: close all handles deterministically.
        with PDFIUM_LOCK, pdfium.PdfDocument(data) as document:
            doc_title = document.get_metadata_value("Title") or None
            parts = []
            for index, page in enumerate(document):
                try:
                    textpage = page.get_textpage()
                    try:
                        parts.append(
                            extract_page_lines(page, textpage, lambda index=index: reference(index))
                        )
                    finally:
                        textpage.close()
                finally:
                    page.close()
        extractor = "pdfium-v2"
    except Exception:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ExtractionError("PDF is password-protected; upload an unlocked copy") from None
        raw_title = (reader.metadata or {}).get("/Title")
        doc_title = raw_title if isinstance(raw_title, str) and raw_title else None
        parts = [page.extract_text() or "" for page in reader.pages]
        extractor = "pypdf-v1"
    text, structure = units(
        parts, "page", pages_without_text=[i + 1 for i, t in enumerate(parts) if not t.strip()]
    )
    if not text.strip():
        raise ExtractionError(
            "no text layer (scanned PDF); configure a profile with vision = true "
            "and defaults.vision in models.toml to enable OCR"
        )
    meta = {"title": doc_title} if isinstance(doc_title, str) and doc_title.strip() else {}
    return Extracted(text, structure, extractor, "application/pdf", meta)


def table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(map(len, rows))
    escaped = [[v.replace("|", "\\|").replace("\n", "<br>") for v in row] for row in rows]
    lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in escaped]
    return "\n".join([lines[0], "| " + " | ".join(["---"] * width) + " |", *lines[1:]])


def docx(data: bytes) -> Extracted:
    document = Document(io.BytesIO(data))
    parts = []
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            style = item.style.name if item.style else ""
            match = re.match(r"Heading ([1-6])", style or "")
            parts.append(("#" * int(match[1]) + " " if match else "") + item.text)
        elif isinstance(item, Table):
            parts.append(table([[c.text for c in row.cells] for row in item.rows]))
    doc_title = document.core_properties.title
    meta = {"title": doc_title} if isinstance(doc_title, str) and doc_title.strip() else {}
    return Extracted(
        normalize("\n\n".join(parts)),
        extractor="docx-v2",
        media_type=OFFICE["docx"],
        metadata=meta,
    )


def pptx(data: bytes) -> Extracted:
    pres = Presentation(io.BytesIO(data))
    parts = []
    for slide in pres.slides:
        blocks = []
        for shape in slide.shapes:
            if isinstance(shape, GraphicFrame) and shape.has_table:
                blocks.append(
                    table([[cell.text for cell in row.cells] for row in shape.table.rows])
                )
            elif isinstance(shape, Shape) and shape.has_text_frame:
                blocks.append(shape.text)
        parts.append("\n\n".join(blocks))
    text, structure = units(parts, "slide")
    doc_title = pres.core_properties.title
    meta = {"title": doc_title} if isinstance(doc_title, str) and doc_title.strip() else {}
    return Extracted(text, structure, "pptx-v2", OFFICE["pptx"], meta)


MAX_XLSX_ROWS = 100_000
MAX_XLSX_COLUMNS = 1_024
MAX_XLSX_CELLS = 1_000_000
MAX_XLSX_CHARS = 16_000_000


def xlsx(data: bytes) -> Extracted:
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:

        def limit() -> None:
            raise ExtractionError(
                "spreadsheet_limit_exceeded: Spreadsheet exceeds extraction limits / "
                "試算表超過擷取限制"
            )

        parts = []
        total_cells = 0
        total_chars = 0
        for sheet in book:
            if (sheet.max_row or 0) > MAX_XLSX_ROWS or (sheet.max_column or 0) > MAX_XLSX_COLUMNS:
                limit()
            rows: list[list[str]] = []
            width = 0
            cell_chars = 0
            prefix_chars = len(sheet.title) + 4 + (2 if parts else 0)
            if total_chars + prefix_chars > MAX_XLSX_CHARS:
                limit()
            for row in sheet.iter_rows(values_only=True):
                width = max(width, len(row))
                row_count = len(rows) + 1
                # table() pads every row to the widest one, including earlier rows.
                if (
                    row_count > MAX_XLSX_ROWS
                    or width > MAX_XLSX_COLUMNS
                    or total_cells + row_count * width > MAX_XLSX_CELLS
                ):
                    limit()
                # Account for padded cells, table separators and its header row.
                overhead = prefix_chars + row_count * (3 * width + 5) + 6 * width + 4
                if total_chars + overhead + cell_chars > MAX_XLSX_CHARS:
                    limit()
                values = []
                for value in row:
                    value = "" if value is None else str(value)
                    cell_chars += len(value) + value.count("|") + 3 * value.count("\n")
                    if total_chars + overhead + cell_chars > MAX_XLSX_CHARS:
                        limit()
                    values.append(value)
                rows.append(values)
            total_cells += len(rows) * width
            total_chars += prefix_chars + cell_chars
            if rows:
                total_chars += len(rows) * (3 * width + 5) + 6 * width + 4
            parts.append("# " + sheet.title + "\n\n" + table(rows))
        text, structure = units(parts, "sheet", sheet_names=book.sheetnames)
        doc_title = book.properties.title if book.properties else None
        meta = {"title": doc_title} if isinstance(doc_title, str) and doc_title.strip() else {}
        return Extracted(text, structure, "xlsx-v2", OFFICE["xlsx"], meta)
    finally:
        book.close()


MAX_EPUB_CHAPTER_BYTES = 64 * 1024 * 1024
MAX_EPUB_TEXT_CHARS = 16_000_000


def epub(data: bytes) -> Extracted:
    doc_title: str | None = None
    with archive(data) as z:
        root = parse_xml(z.read("META-INF/container.xml"))
        rootfile = next(e for e in root.iter() if e.tag.endswith("rootfile"))
        path = rootfile.attrib["full-path"]
        package = parse_xml(z.read(path))
        doc_title = next(
            (
                "".join(e.itertext()).strip()
                for e in package.iter()
                if (e.tag.endswith("}title") or e.tag == "title") and "".join(e.itertext()).strip()
            ),
            None,
        )
        manifest = {
            e.attrib["id"]: e.attrib["href"] for e in package.iter() if e.tag.endswith("}item")
        }
        parts = []
        chapter_bytes = 0
        text_chars = 0
        for node in package.iter():
            if node.tag.endswith("}itemref"):
                name = posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), manifest[node.attrib["idref"]])
                )
                chapter_bytes += z.getinfo(name).file_size
                if chapter_bytes > MAX_EPUB_CHAPTER_BYTES:
                    raise ExtractionError(
                        "epub_limit_exceeded: EPUB exceeds extraction limits / EPUB 超過擷取限制"
                    )
                part = html(z.read(name)).text
                text_chars += len(part) + (2 if text_chars and part else 0)
                if text_chars > MAX_EPUB_TEXT_CHARS:
                    raise ExtractionError(
                        "epub_limit_exceeded: EPUB exceeds extraction limits / EPUB 超過擷取限制"
                    )
                parts.append(part)
    text, structure = units(parts, "chapter")
    meta = {"title": doc_title} if doc_title else {}
    return Extracted(text, structure, "epub-v2", "application/epub+zip", meta)


OFFICE = {
    k: "application/vnd.openxmlformats-officedocument." + v
    for k, v in {
        "docx": "wordprocessingml.document",
        "pptx": "presentationml.presentation",
        "xlsx": "spreadsheetml.sheet",
    }.items()
}
REGISTRY: dict[str, Callable[[bytes], Extracted]] = {
    "application/pdf": pdf,
    "text/html": html,
    "docx": docx,
    "pptx": pptx,
    "xlsx": xlsx,
    "application/epub+zip": epub,
}


def extract(
    data: bytes, filename: str = "", declared: str | None = None, *, charset: str | None = None
) -> Extracted:
    if not data.strip():
        raise ExtractionError("Document is empty; no text could be extracted")
    _, header_charset = content_type(declared)
    charset = charset or header_charset
    media = sniff(data, filename, declared, charset=charset)
    try:
        if media == "text/html":
            result = html(data, charset=charset)
        elif media in REGISTRY:
            result = REGISTRY[media](data)
        elif media.startswith("image/"):
            raise ExtractionError(
                "image understanding is not configured; set vision = true on a model profile "
                "and defaults.vision in models.toml"
            )
        elif media.startswith(("audio/", "video/")):
            raise ExtractionError(
                "Configure GLM_TRANSCRIPTION_BASE_URL and GLM_TRANSCRIPTION_MODEL for audio/video"
            )
        elif (
            media.startswith("text/")
            or media
            in {
                "application/json",
                "application/xml",
                "application/javascript",
                "application/ecmascript",
                "application/typescript",
                "application/sql",
                "application/yaml",
                "application/toml",
            }
            or media.endswith(("+json", "+xml"))
        ):
            text, encoding = decode_text(data, charset=charset)
            if media in {"text/csv", "text/tab-separated-values"}:
                text = table(
                    list(
                        csv.reader(
                            io.StringIO(text), delimiter="\t" if media.endswith("values") else ","
                        )
                    )
                )
            result = Extracted(
                normalize(text),
                extractor=media.split("/")[-1] + "-v2",
                media_type=media,
                metadata={"encoding": encoding},
            )
        else:
            raise UnsupportedMedia(
                f"Detected unsupported type {media}; upload a text, Markdown, HTML, PDF, "
                "Office, CSV/TSV, JSON/XML or EPUB document, "
                "or configure transcription for audio/video."
            )
        if not result.text.strip():
            raise ExtractionError("Document is empty; no text could be extracted")
        return result
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError(
            f"Cannot extract {media}: document may be damaged or unsupported ({type(exc).__name__})"
        ) from exc
