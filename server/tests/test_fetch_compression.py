import gzip
import random
import tracemalloc
import zlib

import pytest
from conftest import Sandbox, present
from ingest_support import http_peer

from glm.channels.adapters import _http
from glm.channels.types import DeliveryError
from glm.db.sql import transaction
from glm.ingest.extract import ExtractionError
from glm.ingest.fetch import fetch
from glm.ingest.settings import IngestSettings
from glm.jobs.context import JobContext
from glm.learn.fetch import Fetcher
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.store import jobs, learn


async def learning_fetcher(db: Sandbox, limit: int) -> Fetcher:
    policy = Policy(language="en")
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, policy)
        await jobs.enqueue(conn, "learn.compression-test")
        job = present(
            await jobs.claim(conn, "compression-test", 300, kinds={"learn.compression-test"})
        )
    fetcher = Fetcher(Runtime(JobContext(db.registry, db.slug, job), policy))
    fetcher.settings.allow_private_urls = True
    fetcher.max_bytes = limit
    return fetcher


@pytest.mark.parametrize("which", ["ingestion", "learning"])
@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_compressed_response_is_limited_before_expansion(
    db: Sandbox, which: str, encoding: str
) -> None:
    limit = 10_485
    data = b"A" * (8 * 1024 * 1024)
    compressed = gzip.compress(data) if encoding == "gzip" else zlib.compress(data)
    assert len(compressed) < limit
    requested = []

    def reply(path, body, headers):
        requested.append(headers.get("accept-encoding"))
        return 200, {"Content-Encoding": encoding, "Content-Type": "text/plain"}, compressed

    fetcher = await learning_fetcher(db, limit) if which == "learning" else None
    async with http_peer(reply) as base:
        tracemalloc.start()
        try:
            with pytest.raises(ExtractionError, match="exceeds"):
                if fetcher:
                    await fetcher.get(base, robots=False, conditional=False)
                else:
                    await fetch(
                        base,
                        IngestSettings(
                            allow_private_urls=True, max_upload_mb=limit / (1024 * 1024)
                        ),
                    )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert requested == ["identity"]
    assert peak < 4 * 1024 * 1024, f"Peak traced allocation was {peak:,} bytes"


@pytest.mark.parametrize("which", ["ingestion", "learning"])
async def test_decoded_size_limit_accepts_compressed_data_at_boundary(
    db: Sandbox, which: str
) -> None:
    limit = 1024
    data = random.Random(1729).randbytes(limit)
    compressed = gzip.compress(data)
    assert len(compressed) > limit

    def reply(path, body, headers):
        assert headers.get("accept-encoding") == "identity"
        return (
            200,
            {"Content-Encoding": "gzip", "Content-Type": "application/octet-stream"},
            compressed,
        )

    fetcher = await learning_fetcher(db, limit) if which == "learning" else None
    async with http_peer(reply) as base:
        if fetcher:
            result = await fetcher.get(base, robots=False, conditional=False)
        else:
            result = await fetch(
                base,
                IngestSettings(allow_private_urls=True, max_upload_mb=limit / (1024 * 1024)),
            )
    assert result.data == data


async def test_channel_download_limits_compressed_expansion() -> None:
    limit = 10_485
    compressed = gzip.compress(b"A" * (8 * 1024 * 1024))
    assert len(compressed) < limit

    def reply(path, body, headers):
        return 200, {"Content-Encoding": "gzip"}, compressed

    async with http_peer(reply) as base:
        tracemalloc.start()
        try:
            with pytest.raises(DeliveryError, match="file_too_large"):
                await _http.download(base, limit, client_key="compression-test")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            await _http.close_client("compression-test")
    assert peak < 4 * 1024 * 1024, f"Peak traced allocation was {peak:,} bytes"


@pytest.mark.parametrize("which", ["ingestion", "learning"])
@pytest.mark.parametrize(
    "form", ["raw-deflate", "gzip-members", "stacked", "stacked-padding", "many-layers"]
)
async def test_compressed_response_variants_are_decoded(db: Sandbox, which: str, form: str) -> None:
    data = random.Random(2468).randbytes(80_000)
    if form == "raw-deflate":
        compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        compressed = compressor.compress(data) + compressor.flush()
        encoding = "deflate"
    elif form == "gzip-members":
        compressed = gzip.compress(data[:30_000]) + gzip.compress(data[30_000:])
        encoding = "gzip"
    elif form == "stacked":
        compressed = zlib.compress(gzip.compress(data))
        encoding = "gzip, deflate"
    elif form == "stacked-padding":
        data = b"nested compressed evidence" * 2
        inner = gzip.compress(data) + gzip.compress(b"") * 500
        compressed = gzip.compress(inner)
        encoding = "gzip, gzip"
        assert len(inner) > len(data)
    else:
        data = b"deeply nested evidence"
        compressed = data
        for _ in range(12):
            compressed = gzip.compress(compressed)
        encoding = ", ".join(["gzip"] * 12)

    def reply(path, body, headers):
        return 200, {"Content-Encoding": encoding}, compressed

    fetcher = await learning_fetcher(db, len(data)) if which == "learning" else None
    async with http_peer(reply) as base:
        if fetcher:
            result = await fetcher.get(base, robots=False, conditional=False)
        else:
            result = await fetch(
                base,
                IngestSettings(allow_private_urls=True, max_upload_mb=len(data) / (1024 * 1024)),
            )
    assert result.data == data


async def test_learning_compressed_expansion_charges_remaining_budget(db: Sandbox) -> None:
    fetcher = await learning_fetcher(db, 10_000)
    fetcher.runtime.policy.megabytes = 1024 / (1024 * 1024)
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, fetcher.runtime.policy)
    compressed = gzip.compress(b"A" * 5000)

    def reply(path, body, headers):
        return 200, {"Content-Encoding": "gzip"}, compressed

    async with http_peer(reply) as base:
        with pytest.raises(learn.BudgetExceeded):
            await fetcher.get(base, robots=False, conditional=False)
    async with db.connection() as conn:
        assert (await learn.usage(conn))["bytes"] == 1024
