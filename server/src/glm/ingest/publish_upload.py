"""Bounded request-local disk spooling for publisher multipart submissions."""

import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import BinaryIO

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header

from glm.api.errors import APIError
from glm.config import Settings
from glm.ingest.publish_models import Declaration


@asynccontextmanager
async def multipart(request: Request, limit: int) -> AsyncIterator[tuple[BinaryIO, Declaration]]:
    content_type, options = parse_options_header(request.headers.get("content-type", ""))
    if content_type != b"multipart/form-data" or not options.get(b"boundary"):
        raise ValueError("Expected multipart/form-data")
    directory = Settings().spool_dir.expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryFile(dir=directory) as file:
        seen: set[bytes] = set()
        name = b""
        headers: dict[bytes, bytes] = {}
        key, val, descriptor = bytearray(), bytearray(), bytearray()
        header_size = size = 0
        finished = False

        def begin() -> None:
            nonlocal name, header_size
            name, header_size = b"", 0
            headers.clear()
            key.clear()
            val.clear()

        def header_field(data: bytes, start: int, end: int) -> None:
            nonlocal header_size
            header_size += end - start
            if header_size > 8192:
                raise ValueError("Multipart headers exceed 8192 bytes")
            key.extend(data[start:end])

        def header_value(data: bytes, start: int, end: int) -> None:
            nonlocal header_size
            header_size += end - start
            if header_size > 8192:
                raise ValueError("Multipart headers exceed 8192 bytes")
            val.extend(data[start:end])

        def header_end() -> None:
            headers[bytes(key).lower()] = bytes(val)
            key.clear()
            val.clear()

        def headers_done() -> None:
            nonlocal name
            _, fields = parse_options_header(headers.get(b"content-disposition", b""))
            name = fields.get(b"name", b"")
            if name not in {b"file", b"document"} or name in seen:
                raise ValueError("Expected exactly one document and one file")
            seen.add(name)

        def part_data(data: bytes, start: int, end: int) -> None:
            nonlocal size
            if name == b"file":
                size += end - start
                if size > limit:
                    raise APIError(413, "input_too_large", "Publisher input exceeds the byte limit")
                file.write(data[start:end])
            elif name == b"document":
                descriptor.extend(data[start:end])
                if len(descriptor) > 16384:
                    raise ValueError("Publisher descriptor exceeds 16384 bytes")
            else:
                raise ValueError("Unknown multipart field")

        def end() -> None:
            nonlocal finished
            finished = True

        parser = MultipartParser(
            options[b"boundary"],
            {
                "on_part_begin": begin,
                "on_header_field": header_field,
                "on_header_value": header_value,
                "on_header_end": header_end,
                "on_headers_finished": headers_done,
                "on_part_data": part_data,
                "on_end": end,
            },
        )
        total = 0
        async for part in request.stream():
            total += len(part)
            if total > limit + 65536:
                raise APIError(413, "input_too_large", "Publisher input exceeds the byte limit")
            parser.write(part)
        parser.finalize()
        if not finished or seen != {b"file", b"document"}:
            raise ValueError("Incomplete publisher multipart body")
        body = Declaration.model_validate_json(descriptor)
        file.seek(0)
        yield file, body
