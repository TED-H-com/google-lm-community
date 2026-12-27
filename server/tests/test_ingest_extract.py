import json
import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from ingest_support import TEXT, documents, http_peer
from pydantic import SecretStr

from glm.embed import estimate_tokens
from glm.ingest.chunk import chunk_text, embedding_text
from glm.ingest.extract import ExtractionError, extract, normalize, sniff
from glm.ingest.fetch import canonical_url, fetch, resolved
from glm.ingest.settings import IngestSettings
from glm.ingest.transcribe import OpenAITranscriber
from glm.ingest.youtube import transcript


@pytest.mark.parametrize("filename", list(documents()))
def test_extractors(filename: str) -> None:
    data = documents()[filename]
    value = extract(data, filename, "image/png")  # wrong declared type must not override bytes
    assert value.text.strip()
    assert value.text == normalize(value.text)
    assert "unwanted" not in value.text
    if filename.endswith((".md", ".txt")):
        assert TEXT in value.text
    for unit in value.structure.get("units", []):
        assert 0 <= unit["char_start"] <= unit["char_end"] <= len(value.text)
    if filename.endswith(".pdf"):
        assert value.structure["pages_without_text"] == [2]
    if filename.endswith(".html"):
        assert "# 研究" in value.text and "[link](https://example.com)" in value.text
        assert "|" in value.text and "- list item" in value.text
        assert value.metadata["published_at"] == "2026-01-01"


def test_normalization_and_failures() -> None:
    assert normalize("e\u0301  \r\n\r\n\r\n\r\n臺灣Ａ😀𠮷\t\r\n") == "é\n\n\n臺灣Ａ😀𠮷"
    assert extract("臺灣😀𠮷".encode("utf-16")).text == "臺灣😀𠮷"
    for data, message in [
        (b"", "empty"),
        (b"\x89PNG\r\n", "image understanding"),
        (b"RIFF0000WAVE", "GLM_TRANSCRIPTION"),
        (b"\x00\x01\x02", "Detected unsupported type"),
    ]:
        with pytest.raises(ExtractionError, match=message):
            extract(data, "wrong.pdf", "application/pdf")
    assert sniff(documents()["paper.pdf"], "wrong.txt", "text/plain") == "application/pdf"
    import io

    from pypdf import PdfWriter

    pdf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=10, height=10)
    writer.write(pdf)
    with pytest.raises(ExtractionError, match="no text layer .*OCR"):
        extract(pdf.getvalue())


@settings(max_examples=100, deadline=None, database=None)
@given(
    st.text(
        alphabet=st.sampled_from(list("研究臺灣Ａ文English .!?。！？；\n\t😀𠮷é#`123")),
        min_size=1,
        max_size=7000,
    )
)
def test_chunk_partition(text: str) -> None:
    if not text.strip():
        return
    # A heading-only source has no evidence to index.
    if all(
        not line.strip() or re.match(r"^ {0,3}#{1,6}[ \t]+.+", line) for line in text.splitlines()
    ):
        with pytest.raises(ExtractionError, match="only headings"):
            chunk_text(text)
        return
    passages = chunk_text(text, "研究 title😀𠮷" * 20)
    assert "".join(c.text_content for c in passages) == text
    assert passages[0].char_start == 0 and passages[-1].char_end == len(text)
    for i, chunk in enumerate(passages):
        assert text[chunk.char_start : chunk.char_end] == chunk.text_content
        assert chunk.char_end > chunk.char_start
        if i:
            assert passages[i - 1].char_end == chunk.char_start
        assert (
            estimate_tokens(
                "passage: "
                + embedding_text(chunk.text_content, "研究 title😀𠮷" * 20, chunk.heading_path)
            )
            <= 512
        )


def test_chunk_structure_and_long_lines() -> None:
    text = "# Intro\n\n" + TEXT + "\n\n## Results\n\n" + "資料庫😀𠮷" * 1500
    chunks = chunk_text(
        text,
        "Report",
        {
            "units": [
                {"page": 1, "char_start": 0, "char_end": 50},
                {"page": 2, "char_start": 50, "char_end": len(text)},
            ]
        },
    )
    assert "".join(c.text_content for c in chunks) == text
    # The tiny introduction joins the first Results passage; its body dominates.
    assert chunks[0].heading_path == "Intro > Results"
    assert chunks[-1].heading_path == "Intro > Results"
    assert chunks[-1].page_to == 2
    for block in (
        "| a | b |\n|---|---|\n| c | d |",
        "- one\n- two",
        "```python\n# literal\nprint('hello')\n```",
    ):
        parts = chunk_text("# Test\n\n" + block)
        assert len(parts) == 1
        assert parts[0].heading_path == "Test"
    assert len(chunk_text("tiny 😀𠮷")) == 1
    assert not re.search(r"[\uFFFD]", "".join(c.text_content for c in chunks))


async def test_fetch_guards_and_limits() -> None:
    def handler(path, body, headers):
        assert "google-lm" in headers["user-agent"]
        if path in {"/redirect", "/loop"}:
            return 302, {"Location": "/page" if path == "/redirect" else "/loop"}, b""
        if path == "/large":
            return 200, {}, b"x" * 3000
        return 200, {"Content-Type": "application/pdf"}, documents()["page.html"]

    async with http_peer(handler) as base:
        with pytest.raises(ExtractionError, match="non-public"):
            await fetch(base)
        settings = IngestSettings(allow_private_urls=True)
        value = await fetch(base + "/redirect", settings)
        assert value.final_url == base + "/page"
        # An explicit response type is authoritative for text; file extensions also carry intent.
        assert extract(value.data, "page.html", value.media_type).media_type == "text/html"
        with pytest.raises(ExtractionError, match="Cannot extract application/pdf"):
            extract(value.data, value.final_url, value.media_type)
        with pytest.raises(ExtractionError, match="redirect limit"):
            await fetch(base + "/loop", settings.model_copy(update={"fetch_redirects": 1}))
        with pytest.raises(ExtractionError, match="exceeds"):
            await fetch(base + "/large", settings.model_copy(update={"max_upload_mb": 0.001}))
    for value in [
        "file:///etc/passwd",
        "ftp://host/file",
        "https://user:secret@example.com",
        "http://x:invalid",
    ]:
        with pytest.raises(ExtractionError):
            canonical_url(value)
    for host in ["127.0.0.1", "[::1]", "169.254.169.254", "10.1.2.3", "192.168.0.2"]:
        with pytest.raises(ExtractionError, match="non-public"):
            await resolved("http://" + host, False)


async def test_transcription_local_endpoint() -> None:
    def handler(path, body, headers):
        assert path == "/v1/audio/transcriptions" and b"test-model" in body
        assert headers["authorization"] == "Bearer test-key"
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "text": "ignored",
                    "segments": [
                        {"start": 0.2, "end": 1.2, "text": "臺灣😀𠮷"},
                        {"start": 1.5, "end": 2.0, "text": "English"},
                    ],
                }
            ).encode(),
        )

    async with http_peer(handler) as base:
        result = await OpenAITranscriber(
            IngestSettings(
                transcription_base_url=base + "/v1",
                transcription_model="test-model",
                transcription_api_key=SecretStr("test-key"),
            )
        ).transcribe(b"RIFF0000WAVE", "a.wav", "audio/wav")
        assert result.text == "臺灣😀𠮷\nEnglish"
        assert result.structure["segments"][0] == {
            "char_start": 0,
            "char_end": 4,
            "start_seconds": 0.2,
            "end_seconds": 1.2,
        }
    with pytest.raises(ExtractionError, match="GLM_TRANSCRIPTION_BASE_URL"):
        await OpenAITranscriber(IngestSettings()).transcribe(b"x", "a", "audio/wav")


async def test_youtube_best_effort() -> None:
    from glm.ingest.fetch import Fetched

    async with http_peer(
        lambda *_: (
            200,
            {},
            '<transcript><text start="1.5" dur="2">臺灣😀𠮷</text></transcript>'.encode(),
        )
    ) as base:
        page = Fetched(
            (
                '"captionTracks":' + json.dumps([{"baseUrl": base, "languageCode": "zh-TW"}])
            ).encode(),
            "text/html",
            "https://youtube.com/watch?v=test",
        )
        result, raw = await transcript(page, IngestSettings(allow_private_urls=True))
        assert result.text == "臺灣😀𠮷" and raw.data.startswith(b"<transcript>")
        assert result.structure["segments"][0]["start_seconds"] == 1.5
    with pytest.raises(ExtractionError, match="unavailable"):
        await transcript(Fetched(b"none", "text/html", "https://youtube.com"), IngestSettings())


def test_small_blocks_at_chunk_boundary_and_long_line() -> None:
    for block in [
        "```python\n# literal\n\nprint('hello')\n```",
        "- one\n- two\n- three",
        "| a | b |\n|---|---|\n| c | d |",
    ]:
        text = (
            "# Intro\n\n"
            + "Evidence improves research. " * 58
            + "\n\n"
            + block
            + "\n\n"
            + "Next paragraph. " * 200
        )
        pieces = chunk_text(text)
        assert any(block in p.text_content for p in pieces)
        assert "".join(p.text_content for p in pieces) == text
    text = "研究 evidence😀𠮷" * 10000
    pieces = chunk_text(text)
    assert "".join(p.text_content for p in pieces) == text
    assert len(pieces) > 100


def test_xml_entities_and_malformed_archives() -> None:
    from glm.ingest.xml import parse_xml

    with pytest.raises(ValueError, match="declarations"):
        parse_xml(b'<!DOCTYPE a [<!ENTITY ext SYSTEM "file:///etc/passwd">]><a>&ext;</a>')
    from zipfile import BadZipFile

    with pytest.raises(BadZipFile):
        extract(b"PK\x03\x04bad zip", "a.docx")


async def test_redirect_rechecks_guard_and_dns_pin() -> None:
    settings = IngestSettings(allow_private_urls=True)

    def handler(path, body, headers):
        if path == "/redirect":
            settings.allow_private_urls = False
            return 302, {"Location": "/private-target"}, b""
        return 200, {}, b"never fetched"

    async with http_peer(handler) as base:
        with pytest.raises(ExtractionError, match="non-public"):
            await fetch(base + "/redirect", settings)
        pinned, host = await resolved(base.replace("127.0.0.1", "localhost"), True)
        assert host == "localhost" and all("localhost" not in target for target in pinned)
