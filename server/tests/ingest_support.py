"""Original tiny bilingual fixtures and an ephemeral local HTTP peer."""

import asyncio
import io
import zipfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.shapes.autoshape import Shape
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

TEXT = "資料庫保存科學證據。臺灣研究者比較結果。😀𠮷\n\nDatabases store scientific evidence."


def documents() -> dict[str, bytes]:
    result = {
        "note.md": ("# 研究\n\n" + TEXT).encode(),
        "plain.txt": TEXT.encode(),
        "code.py": 'def hello():\n    return "臺灣😀𠮷"\n'.encode(),
        "data.json": '{"臺灣":"😀𠮷", "count": 2}'.encode(),
        "table.csv": "名稱,結果\n臺灣,成功\nEnglish,yes".encode(),
        "page.html": (
            "<html><head><title>研究</title>"
            '<meta property="article:published_time" content="2026-01-01"></head>'
            "<body><nav>unwanted</nav><article><h1>研究</h1><p>" + TEXT + "</p>"
            '<ul><li>list item</li></ul><a href="https://example.com">link</a>'
            "<table><tr><th>A</th><th>B</th></tr><tr><td>C</td><td>D</td></tr></table></article></body></html>"
        ).encode(),
    }
    doc = Document()
    doc.add_heading("研究", 1)
    doc.add_paragraph(TEXT)
    doc.add_table(rows=1, cols=2).cell(0, 0).text = "表格"
    out = io.BytesIO()
    doc.save(out)
    result["document.docx"] = out.getvalue()
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[1])
    title = slide.shapes.title
    assert title is not None
    title.text = "研究"
    body = slide.placeholders[1]
    assert isinstance(body, Shape)
    body.text = TEXT
    slide = ppt.slides.add_slide(ppt.slide_layouts[1])
    title = slide.shapes.title
    assert title is not None
    title.text = "Second slide"
    out = io.BytesIO()
    ppt.save(out)
    result["slides.pptx"] = out.getvalue()
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "研究"
    sheet.append(["名稱", "結果"])
    sheet.append(["臺灣😀𠮷", 42])
    book.create_sheet("English").append(["Database", "Evidence"])
    out = io.BytesIO()
    book.save(out)
    book.close()
    result["sheets.xlsx"] = out.getvalue()
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 40 700 Td (Databases store scientific evidence.) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_blank_page(width=600, height=800)
    out = io.BytesIO()
    writer.write(out)
    result["paper.pdf"] = out.getvalue()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>',
        )
        z.writestr(
            "OPS/book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="c1" href="chapter.xhtml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        z.writestr(
            "OPS/chapter.xhtml", "<html><body><h1>研究</h1><p>" + TEXT + "</p></body></html>"
        )
    result["book.epub"] = out.getvalue()
    return result


Handler = Callable[[str, bytes, dict[str, str]], tuple[int, dict[str, str], bytes]]


@asynccontextmanager
async def http_peer(handler: Handler) -> AsyncIterator[str]:
    tasks: set[asyncio.Task] = set()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin1").split("\r\n")
            path = lines[0].split()[1]
            headers = {
                k.lower(): v.strip()
                for k, v in (line.split(":", 1) for line in lines[1:] if ":" in line)
            }
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            status, response_headers, data = handler(path, body, headers)
            response_headers = {
                "Content-Length": str(len(data)),
                "Connection": "close",
                **response_headers,
            }
            writer.write(
                (
                    f"HTTP/1.1 {status} Response\r\n"
                    + "".join(f"{k}: {v}\r\n" for k, v in response_headers.items())
                    + "\r\n"
                ).encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(serve(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(connect, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()
        await server.wait_closed()
        if tasks:
            await asyncio.gather(*tasks)
