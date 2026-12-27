"""Review regressions: real encodings, original HTML/CID fixtures and exact partitions."""

import asyncio
import io
import json
import re
import socket
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox
from hypothesis import example, given, settings
from hypothesis import strategies as st
from ingest_support import http_peer
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas
from test_ingest_pipeline import work

from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.embed import estimate_tokens
from glm.ingest import service
from glm.ingest.chunk import HEADING, Partition, chunk_text, embedding_text
from glm.ingest.encoding import han_ratio
from glm.ingest.extract import ExtractionError, extract
from glm.ingest.fetch import Fetched, fetch
from glm.ingest.settings import IngestSettings
from glm.ingest.youtube import transcript
from glm.store import ingestion

ENCODINGS = [
    (
        "cp950",
        "report.csv",
        "名稱,研究結果\n臺灣,資料庫保存科學證據\n臺北,資訊系統協助研究人員整理資料\n",
    ),
    (
        "gb18030",
        "report.txt",
        "研究人员使用数据库整理科学证据，并且比较不同的研究结果。这份报告介绍信息系统如何保存资料。",
    ),
    (
        "shift_jis",
        "report.md",
        "日本の研究者は図書館で資料を調べます。科学的な証拠を整理して、研究の結果を比較します。",
    ),
]


@pytest.mark.parametrize("encoding,filename,text", ENCODINGS)
def test_legacy_text_encodings(encoding: str, filename: str, text: str) -> None:
    raw = text.encode(encoding)
    value = extract(raw, filename)
    assert raw.decode(value.metadata["encoding"]) == text
    if filename.endswith("csv"):
        assert "名稱" in value.text and "臺灣" in value.text and "|" in value.text
    else:
        assert value.text == text
    assert value.metadata["encoding"] not in {"utf-8", "utf-8-sig"}


@pytest.mark.parametrize(
    "declaration",
    ['<meta charset="big5">', '<meta http-equiv="Content-Type" content="text/html; charset=big5">'],
)
def test_big5_html_meta(declaration: str) -> None:
    text = "臺灣研究人員以科學證據比較資訊系統。這份文章保存原作者的繁體中文。"
    raw = (
        f"<html><head>{declaration}</head><body><article><h1>研究報告</h1>"
        f"<p>{text}</p></article></body></html>"
    ).encode("big5")
    value = extract(raw)
    assert text in value.text and value.metadata["encoding"] == "big5"


@pytest.mark.parametrize("meta", ["", '<meta charset="utf-8">'])
async def test_header_charset_reaches_ingest_and_metadata(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, meta: str
) -> None:
    monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "1")
    text = "臺灣研究者保存原始科學證據，沒有改寫任何內容。"
    raw = (
        f'<html lang="zh-Hant"><head>{meta}</head>'
        f"<body><article><p>{text}</p></article></body></html>"
    ).encode("big5")
    async with http_peer(
        lambda *_: (200, {"Content-Type": "text/html; charset=Big5"}, raw)
    ) as base:
        fetched = await fetch(base, IngestSettings(allow_private_urls=True))
        assert fetched.charset == "big5"
        assert (
            text in extract(fetched.data, declared=fetched.media_type, charset=fetched.charset).text
        )
        async with db.connection() as conn, transaction(conn):
            result = await service.create(
                conn,
                SourceCreate(kind="url", origin_uri=base),
            )
        await work(db)
        async with db.connection() as conn:
            source = await ingestion.detail(conn, result["source"]["id"])
            assert source["status"] == "ready"
            assert source["metadata"]["encoding"] == "big5"
            assert source["metadata"]["han_ratio"] == 1.0
            assert source["provenance"] == "original"


def test_binary_still_refused() -> None:
    with pytest.raises(ExtractionError, match="Detected unsupported type"):
        extract(b"\x7fELF\0\x01\x02\x03" + bytes(range(256)), "report.csv")


def html_fixture(kind: str) -> tuple[bytes, list[str], list[str]]:
    metadata = (
        '<html lang="zh-Hant-TW">'
        "<head>"
        "<title>研究新聞</title>"
        '<meta name="author" content="林研究">'
        '<meta property="og:site_name" content="研究站">'
        '<meta property="article:published_time" content="2026-11-10">'
        "</head>"
    )
    noise = (
        "<nav>NAVIGATIONNOISE</nav>"
        "<aside>SIDEBARNOISE</aside>"
        '<div id="cookie-banner">COOKIENOISE</div>'
        '<div class="related-links">RELATEDNOISE</div>'
        "<form>FORMNOISE</form>"
    )
    gone = ["NAVIGATIONNOISE", "SIDEBARNOISE", "COOKIENOISE", "RELATEDNOISE", "FORMNOISE"]
    if kind == "news":
        article = (
            "<article><h1>Research evidence</h1><p>"
            + "The team compared original measurements and verified the evidence. " * 15
            + '</p><p>NEWSREQUIRED</p></article><div id="comments">COMMENTNOISE</div>'
        )
        wanted = ["NEWSREQUIRED", "Research evidence"]
        gone += ["COMMENTNOISE"]
    elif kind == "documentation":
        article = (
            "<main>"
            "<h1>Database documentation</h1>"
            "<p>DOCREQUIRED</p>"
            "<pre>"
            '<code>def find_evidence():\n    return "original"</code>'
            "</pre>"
            "<table>"
            "<tr>"
            "<th>Column</th>"
            "<th>Meaning</th>"
            "</tr>"
            "<tr>"
            "<td>source_id</td>"
            "<td>Original document</td>"
            "</tr>"
            "</table>"
            "<ul>"
            "<li>LISTREQUIRED</li>"
            "</ul>"
            '<a href="https://example.com/evidence">Evidence link</a>'
            "</main>"
        )
        wanted = [
            "DOCREQUIRED",
            "def find_evidence():",
            'return "original"',
            r"| source\_id |",
            "LISTREQUIRED",
            "[Evidence link](https://example.com/evidence)",
        ]
    elif kind == "index":
        article = "".join(
            f"<article><h2>Story {i}</h2><p>ARTICLE{i} "
            + "Independent research contains original evidence. " * 10
            + "</p></article>"
            for i in range(3)
        )
        wanted = ["ARTICLE0", "ARTICLE1", "ARTICLE2"]
    else:
        article = (
            '<div class="post"><h1>臺灣的研究筆記</h1><p>'
            + "臺灣研究者使用原始資料，仔細比較每一項證據，保留作者的文字。" * 15
            + "</p><p>繁體中文、全形Ａ、😀𠮷。</p></div>"
        )
        wanted = ["臺灣的研究筆記", "繁體中文、全形Ａ、😀𠮷。"]
    return (metadata + "<body>" + noise + article + "</body></html>").encode(), wanted, gone


@pytest.mark.parametrize("kind", ["news", "documentation", "index", "blog"])
def test_main_content(kind: str) -> None:
    raw, wanted, gone = html_fixture(kind)
    value = extract(raw)
    assert all(word in value.text for word in wanted), value.text
    assert all(word not in value.text for word in gone), value.text
    assert (
        value.metadata.items()
        >= {
            "title": "研究新聞",
            "author": "林研究",
            "site_name": "研究站",
            "published_at": "2026-11-10",
            "language": "zh-Hant-TW",
        }.items()
    )


def cid_pdf(font: str, text: str) -> bytes:
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    file = io.BytesIO()
    canvas = Canvas(file)
    canvas.setFont(font, 12)
    canvas.drawString(40, 700, text)
    canvas.showPage()
    canvas.showPage()  # include a blank page to verify page-map behavior
    canvas.save()
    return file.getvalue()


@pytest.mark.parametrize(
    "font,text",
    [
        ("MSung-Light", "臺灣研究人員使用資料庫整理科學證據。"),
        ("HeiseiMin-W3", "日本の研究者は図書館で資料を調べます。"),
    ],
)
def test_cid_pdf(font: str, text: str) -> None:
    raw = cid_pdf(font, text)
    reader = PdfReader(io.BytesIO(raw))
    resources = reader.pages[0]["/Resources"]
    assert isinstance(resources, DictionaryObject)
    font_map = resources["/Font"]
    assert isinstance(font_map, DictionaryObject)
    fonts = [font.get_object() for font in font_map.values()]
    cid = next(
        font
        for font in fonts
        if isinstance(font, DictionaryObject) and font["/Subtype"] == "/Type0"
    )
    assert "/ToUnicode" not in cid
    descendants = cid["/DescendantFonts"]
    assert isinstance(descendants, ArrayObject)
    descendant = descendants[0].get_object()
    assert isinstance(descendant, DictionaryObject)
    assert descendant["/Subtype"] == "/CIDFontType0"
    result = extract(raw)
    assert result.text == text and result.extractor == "pdfium-v2"
    assert result.structure["pages_without_text"] == [2]
    assert result.structure["units"][0] == {"page": 1, "char_start": 0, "char_end": len(text)}
    print("CID", font, "pypdf alone:", repr(PdfReader(io.BytesIO(raw)).pages[0].extract_text()))


def test_pdfium_failure_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    import glm.ingest.extract as extraction

    raw = cid_pdf("MSung-Light", "臺灣研究資料。")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("PDFium could not load this file")

    monkeypatch.setattr(extraction.pdfium, "PdfDocument", fail)
    result = extract(raw)
    assert result.extractor == "pypdf-v1" and result.text == "臺灣研究資料。"
    assert result.structure["pages_without_text"] == [2]


def check_partition(text: str, *, title: str = "研究") -> None:
    parts = chunk_text(text, title)
    assert "".join(p.text_content for p in parts) == text
    for i, part in enumerate(parts):
        assert text[part.char_start : part.char_end] == part.text_content
        assert not all(
            not line.strip() or HEADING.match(line) for line in part.text_content.splitlines()
        )
        assert (
            estimate_tokens(
                "passage: " + embedding_text(part.text_content, title, part.heading_path)
            )
            <= 512
        )
        if i:
            assert parts[i - 1].char_end == part.char_start
        if (
            part.char_end < len(text)
            and text[part.char_end - 1] == "."
            and not text[part.char_end].isspace()
        ):
            left = re.search(r"\S+$", text[: part.char_end])
            right = re.match(r"\S+", text[part.char_end :])
            assert left and right and estimate_tokens(left[0] + right[0]) > 240
    partition = Partition(text, title, "passage: ", 300, 512)
    for i, part in enumerate(parts):
        if (part.token_estimate or 0) < 40 and len(parts) > 1:
            if i:
                assert partition.size(parts[i - 1].char_start, part.char_end) > 512
            if i + 1 < len(parts):
                assert partition.size(part.char_start, parts[i + 1].char_end) > 512


def test_headings_attach_and_dominant_path() -> None:
    text = (
        "# Empty parent\n\n## Short\nA few words.\n\n## Main\n"
        + "The evidence describes scientific research. " * 15
        + "\n\n## Terminal heading\n"
    )
    check_partition(text)
    parts = chunk_text(text)
    assert len(parts) == 1 and parts[0].heading_path == "Empty parent > Main"
    with pytest.raises(ExtractionError, match="only headings"):
        chunk_text("# Title\n\n## Empty section\n")


@pytest.mark.parametrize("kind", ["table", "paragraph", "list", "code"])
def test_large_structured_blocks(kind: str) -> None:
    rows = [
        f"| {i} | src/providers/openai.ts version 3.5 https://example.com/a.b |\n"
        for i in range(300)
    ]
    content = {
        "table": "| Index | Path |\n|---|---|\n" + "".join(rows),
        "paragraph": (
            "臺灣研究者保留完整的原始證據，仔細檢查引用資料：確認作者、版本與每一個字元的位置\n"
            * 150
        ),
        "list": "".join(
            f"- src/providers/openai.ts version 3.5 https://example.com/a.b item {i}\n"
            for i in range(300)
        ),
        "code": "```python\n"
        + "".join(f'path_{i} = "src/providers/openai.ts"  # version 3.5\n' for i in range(300))
        + "```\n",
    }[kind]
    text = "# Research\n\n## Details\n\n" + content
    check_partition(text)
    if kind in {"table", "list", "code"}:
        assert all(text[c.char_end - 1] == "\n" for c in chunk_text(text)[:-1])
    if kind == "table":
        with pytest.raises(ExtractionError, match="table row exceeds"):
            chunk_text("| " + "資料庫研究證據，" * 300 + " |")


@settings(max_examples=60, deadline=None, database=None)
@example(sections=[("資料庫，證據。", 52)])
@given(
    st.lists(
        st.tuples(
            st.sampled_from(
                ["src/openai.ts", "3.5", "https://example.com/a.b", "資料庫，證據。", "臺灣😀𠮷"]
            ),
            st.integers(1, 80),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_partition_boundary_properties(sections: list[tuple[str, int]]) -> None:
    text = (
        "# Parent\n\n"
        + "".join(
            f"## Section {i}\n\n" + (token + " ") * n + "\n\n"
            for i, (token, n) in enumerate(sections)
        )
        + "## Final heading\n"
    )
    check_partition(text)


def test_document_corpus_has_no_heading_only_or_dot_cuts() -> None:
    root = Path(__file__).resolve().parents[2]
    for path in [*root.glob("docs/*.md"), *root.glob("docs/research/*.md"), root / "web/DESIGN.md"]:
        text = path.read_text()
        parts = chunk_text(text, path.name)
        assert "".join(c.text_content for c in parts) == text
        assert not [
            c
            for c in parts
            if all(line.startswith("#") or not line.strip() for line in c.text_content.splitlines())
        ], path
        assert not [
            c
            for c in parts
            if c.text_content.endswith(".")
            and c.char_end < len(text)
            and not text[c.char_end].isspace()
        ], path


@pytest.mark.parametrize(
    "text,expected",
    [("臺灣ABC𠮷😀", 0.5), ("中文，English!", 0.22), ("𠮷〇Ａカ", 0.33), ("123😀!?", None)],
)
def test_han_ratio(text: str, expected: float | None) -> None:
    assert han_ratio(text) == expected


@pytest.mark.parametrize("automatic,method", [(True, "captions"), (False, "manual_captions")])
async def test_caption_extraction_metadata(automatic: bool, method: str) -> None:
    async with http_peer(
        lambda *_: (
            200,
            {},
            '<transcript><text start="0" dur="1">臺灣研究</text></transcript>'.encode(),
        )
    ) as base:
        track = {"baseUrl": base, "languageCode": "zh-TW", "kind": "asr" if automatic else ""}
        page = Fetched(('"captionTracks":' + json.dumps([track])).encode(), "text/html", base)
        value, _ = await transcript(page, IngestSettings(allow_private_urls=True))
        assert value.metadata["extraction"] == {"method": method, "model": None}


@pytest.mark.parametrize("status", [403, 404])
async def test_http_status_in_error(status: int) -> None:
    async with http_peer(lambda *_: (status, {}, b"SECRET_RESPONSE")) as base:
        with pytest.raises(ExtractionError, match=f"HTTP {status}") as caught:
            await fetch(base + "/?token=SECRET_QUERY", IngestSettings(allow_private_urls=True))
        assert "SECRET" not in str(caught.value)


async def test_resolved_address_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def addresses(host: str, port: int, *args: Any, **kwargs: Any) -> list:
        if host == "fallback.test":
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            ]
        return await resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", addresses)
    seen = []
    async with http_peer(
        lambda path, body, headers: (seen.append(headers["host"]) or 200, {}, b"fallback succeeded")
    ) as base:
        target = base.replace("127.0.0.1", "fallback.test")
        result = await fetch(target, IngestSettings(allow_private_urls=True, fetch_timeout=2))
        assert result.data == b"fallback succeeded" and seen[0].startswith("fallback.test:")
        # Reject a mixed DNS set before trying any address with the guard enabled.
        with pytest.raises(ExtractionError, match="non-public"):
            await fetch(target)


def test_html_coverage_fallback_and_jsonld(monkeypatch: pytest.MonkeyPatch) -> None:
    import glm.ingest.html as html_module

    class TeaserOnly:
        def __init__(self, text: str) -> None:
            pass

        def summary(self, html_partial: bool) -> str:
            return "<article><p>Only a teaser.</p></article>"

    monkeypatch.setattr(html_module, "Document", TeaserOnly)
    raw, wanted, gone = html_fixture("documentation")
    result = extract(raw)
    assert all(word in result.text for word in wanted)
    assert all(word not in result.text for word in gone)
    assert result.metadata["extraction"]["extractor"] == "cleaned_page"
    structured = {
        "@graph": [
            {
                "@type": "NewsArticle",
                "headline": "原始研究",
                "author": [{"name": "陳研究"}],
                "publisher": {"name": "研究站"},
                "datePublished": "2026-11-10",
                "inLanguage": "zh-Hant",
            }
        ]
    }
    page = (
        '<html><head><script type="application/ld+json">'
        + json.dumps(structured)
        + "</script></head><body><article><header><h1>原始研究</h1></header>"
        "<p>保存證據、作者、出版日期與語言。</p></article></body></html>"
    ).encode()
    value = extract(page)
    assert "# 原始研究" in value.text
    assert (
        value.metadata.items()
        >= {
            "title": "原始研究",
            "author": "陳研究",
            "site_name": "研究站",
            "published_at": "2026-11-10",
            "language": "zh-Hant",
        }.items()
    )


async def test_han_ratio_removed_on_letterless_edit(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        result = await service.create(
            conn, SourceCreate(kind="note", provenance="derived"), "臺灣ABC𠮷😀".encode()
        )
    await work(db)
    source_id = result["source"]["id"]
    async with db.connection() as conn, transaction(conn):
        source = await ingestion.detail(conn, source_id)
        assert source["metadata"]["han_ratio"] == 0.5 and source["provenance"] == "derived"
        await service.edit(conn, source_id, "123😀!?", None, None)
    await work(db)
    async with db.connection() as conn:
        source = await ingestion.detail(conn, source_id)
        assert "han_ratio" not in source["metadata"] and source["provenance"] == "derived"
