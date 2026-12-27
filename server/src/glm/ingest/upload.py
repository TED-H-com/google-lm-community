"""Bound multipart parsing before buffering a whole request; disk spool is request-local."""

import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, BinaryIO

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header

from glm.api.errors import APIError
from glm.config import Settings
from glm.ingest.settings import IngestSettings


@asynccontextmanager
async def multipart(
    request: Request,
) -> AsyncIterator[tuple[BinaryIO, str, str | None, str | None]]:
    content_type, options = parse_options_header(request.headers.get("content-type", ""))
    if content_type != b"multipart/form-data" or not options.get(b"boundary"):
        raise APIError(422, "validation_error", "Expected multipart/form-data with file field")
    directory = Settings().spool_dir.expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryFile(dir=directory) as file:
        state: dict[str, Any] = {
            "count": 0,
            "bytes": 0,
            "filename": "upload",
            "media": None,
            "title": None,
            "finished": False,
        }
        headers: dict[bytes, bytes] = {}
        header_name, header_value, field_data = bytearray(), bytearray(), bytearray()
        field_name = b""

        def begin() -> None:
            nonlocal field_name
            headers.clear()
            field_data.clear()
            field_name = b""

        def header_field(data: bytes, start: int, end: int) -> None:
            header_name.extend(data[start:end])

        def header_part(data: bytes, start: int, end: int) -> None:
            header_value.extend(data[start:end])

        def header_end() -> None:
            headers[bytes(header_name).lower()] = bytes(header_value)
            header_name.clear()
            header_value.clear()

        def headers_done() -> None:
            nonlocal field_name
            _, opts = parse_options_header(headers.get(b"content-disposition", b""))
            field_name = opts.get(b"name", b"")
            if field_name == b"file":
                state["count"] += 1
                if state["count"] > 1:
                    raise APIError(422, "validation_error", "Exactly one file is required")
                state["filename"] = Path(
                    opts.get(b"filename", b"upload").decode("utf-8", "replace").replace("\\", "/")
                ).name[:255]
                state["media"] = (
                    headers.get(b"content-type", b"").decode("ascii", "replace") or None
                )

        def part_data(data: bytes, start: int, end: int) -> None:
            if field_name == b"file":
                state["bytes"] += end - start
                if state["bytes"] > IngestSettings().max_bytes:
                    raise APIError(413, "upload_too_large", "File exceeds GLM_MAX_UPLOAD_MB")
                file.write(data[start:end])
            else:
                field_data.extend(data[start:end])
                if len(field_data) > 4096:
                    raise APIError(422, "validation_error", "Multipart field is too long")

        def part_end() -> None:
            if field_name == b"title":
                state["title"] = field_data.decode("utf-8")

        def end() -> None:
            state["finished"] = True

        parser = MultipartParser(
            options[b"boundary"],
            {
                "on_part_begin": begin,
                "on_header_field": header_field,
                "on_header_value": header_part,
                "on_header_end": header_end,
                "on_headers_finished": headers_done,
                "on_part_data": part_data,
                "on_part_end": part_end,
                "on_end": end,
            },
        )
        total = 0
        try:
            async for block in request.stream():
                total += len(block)
                if total > IngestSettings().max_bytes + 65536:
                    raise APIError(413, "upload_too_large", "Upload exceeds GLM_MAX_UPLOAD_MB")
                parser.write(block)
                if (
                    len(header_name)
                    + len(header_value)
                    + sum(len(k) + len(v) for k, v in headers.items())
                    > 8192
                ):
                    raise APIError(422, "validation_error", "Multipart headers are too long")
            parser.finalize()
        except APIError:
            raise
        except Exception as exc:
            raise APIError(422, "validation_error", "Malformed multipart upload") from exc
        if state["count"] != 1 or not state["finished"]:
            raise APIError(422, "validation_error", "A complete file field is required")
        file.seek(0)
        yield file, state["filename"], state["media"], state["title"]
