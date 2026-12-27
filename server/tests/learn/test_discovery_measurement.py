"""Opt-in discovery download/retention measurement, with an optional historical fetcher."""

import asyncio
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
from ingest_support import http_peer
from learn_support import Sandbox

from glm.db.sql import one, transaction
from glm.jobs.context import JobContext
from glm.learn.fetch import Fetcher
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.store import jobs, learn


@pytest.mark.skipif(not os.getenv("GLM_LEARN_MEASURE"), reason="opt-in workload measurement")
async def test_discovery_bytes(db: Sandbox, tmp_path: Path) -> None:
    fetcher_type = Fetcher
    revision = os.getenv("GLM_LEARN_FETCH_REV")
    if revision:
        historical = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "show", revision + ":server/src/glm/learn/fetch.py"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=10,
            )
        ).stdout
        path = tmp_path / "historical_fetch.py"
        path.write_bytes(historical)
        spec = importlib.util.spec_from_file_location("historical_fetch", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fetcher_type = module.Fetcher

    sizes = {f"/feed/{i}": 200000 for i in range(5)}
    sizes["/sitemap"] = 500000
    sizes.update({f"/preview/{i}": 250000 for i in range(20)})
    received = []

    def handler(path, body, headers):
        size = 50000 if path == "/robots.txt" else sizes[path]
        received.append(size)
        data = b"User-agent: *\nAllow: /\n#" if path == "/robots.txt" else b""
        return 200, {"Content-Type": "text/plain"}, data + b"x" * (size - len(data))

    policy = Policy(language="en", megabytes=20)
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, policy)
        await jobs.enqueue(conn, "learn.test", {})
        job = await jobs.claim(conn, "discovery-measurement", 300, kinds=["learn.test"])
        before = await one(conn, "select count(*) n from blobs")
    assert job and before
    runtime = Runtime(JobContext(db.registry, db.slug, job), policy)
    async with http_peer(handler) as base:
        fetcher = fetcher_type(runtime)
        for route in sizes:
            await fetcher.get(base + route)
    async with db.connection() as conn:
        after = await one(conn, "select count(*) n from blobs")
        usage = await learn.usage(conn)
    assert after and after["n"] == before["n"]
    assert sum(received) == usage["bytes"] == 6550000
    print(
        "DISCOVERY",
        json.dumps(
            {
                "revision": revision or "working",
                "download_bytes": sum(received),
                "blob_growth": after["n"] - before["n"],
                "usage": usage,
            }
        ),
    )
