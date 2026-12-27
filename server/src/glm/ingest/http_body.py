"""Decode HTTP content codings without allocating an unbounded expanded chunk."""

import zlib
from collections.abc import AsyncIterator, Iterator

import httpx

BLOCK_SIZE = 64 * 1024


class DecodedSizeExceeded(Exception):
    """The decoded response exceeds the caller's byte allowance."""


class _Decoder:
    def __init__(self, coding: str, block_size: int) -> None:
        self.coding = coding
        self.block_size = block_size
        self.decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS if coding == "gzip" else 15)
        self.first = True
        self.prefix = b""
        self.ended = False

    def decode(self, data: bytes) -> Iterator[bytes]:
        if self.coding == "deflate" and self.first:
            data = self.prefix + data
            if len(data) < 2:
                self.prefix = data
                return
            self.prefix = b""
        while data and not (self.ended and self.coding == "deflate"):
            if self.ended:
                self.decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                self.ended = False
            try:
                output = self.decompressor.decompress(data, self.block_size)
            except zlib.error as exc:
                if self.coding == "deflate" and self.first:
                    self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    try:
                        output = self.decompressor.decompress(data, self.block_size)
                    except zlib.error as raw_exc:
                        raise httpx.DecodingError("Invalid compressed response") from raw_exc
                else:
                    raise httpx.DecodingError("Invalid compressed response") from exc
            self.first = False
            if self.decompressor.eof:
                self.ended = True
                data = self.decompressor.unused_data
            else:
                data = self.decompressor.unconsumed_tail
            if output:
                yield output

    def finish(self) -> Iterator[bytes]:
        if self.ended:
            return
        while True:
            try:
                output = self.decompressor.decompress(b"", self.block_size)
            except zlib.error as exc:
                raise httpx.DecodingError("Invalid compressed response") from exc
            if not output:
                return
            yield output


def _decode(data: bytes, decoders: list[_Decoder]) -> Iterator[bytes]:
    pending: list[tuple[int, Iterator[bytes]]] = [(0, iter((data,)))]
    while pending:
        index, pieces = pending[-1]
        try:
            piece = next(pieces)
        except StopIteration:
            pending.pop()
            continue
        if index == len(decoders):
            yield piece
        else:
            pending.append((index + 1, decoders[index].decode(piece)))


async def decoded_body(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    """Yield decoded bytes, rejecting before more than the allowed output is retained."""
    codings = [c.strip().lower() for c in response.headers.get("content-encoding", "").split(",")]
    codings = [c for c in codings if c and c != "identity"]
    if any(c not in {"gzip", "deflate"} for c in codings):
        raise httpx.DecodingError("Unsupported content encoding")
    decoders = [_Decoder(c, min(BLOCK_SIZE, limit + 1)) for c in reversed(codings)]
    total = 0
    async for raw in response.aiter_raw(chunk_size=BLOCK_SIZE):
        for part in _decode(raw, decoders):
            total += len(part)
            if total > limit:
                raise DecodedSizeExceeded
            yield part
    for index, decoder in enumerate(decoders):
        for remaining in decoder.finish():
            for part in _decode(remaining, decoders[index + 1 :]):
                total += len(part)
                if total > limit:
                    raise DecodedSizeExceeded
                yield part
