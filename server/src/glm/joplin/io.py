"""Request-local disk spools. No database session survives a client network transfer."""

import tempfile
from collections.abc import AsyncIterable
from typing import Any, BinaryIO

from starlette.responses import StreamingResponse

from glm.config import Settings


class BodyTooLarge(ValueError):
    pass


def spool() -> BinaryIO:
    directory = Settings().spool_dir.expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tempfile.TemporaryFile(dir=directory)


async def receive(stream: AsyncIterable[bytes], limit: int) -> BinaryIO:
    file = spool()
    try:
        size = 0
        async for part in stream:
            size += len(part)
            if size > limit:
                raise BodyTooLarge("File exceeds the configured upload limit")
            file.write(part)
        file.seek(0)
        return file
    except BaseException:
        file.close()
        raise


class DiskResponse(StreamingResponse):
    def __init__(
        self, file: BinaryIO, *, start: int = 0, length: int | None = None, **kwargs: Any
    ) -> None:
        self.file = file
        file.seek(start)

        async def chunks():
            remaining = length
            while remaining is None or remaining > 0:
                part = file.read(
                    min(1024 * 1024, remaining) if remaining is not None else 1024 * 1024
                )
                if not part:
                    break
                if remaining is not None:
                    remaining -= len(part)
                yield part

        super().__init__(chunks(), **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()
