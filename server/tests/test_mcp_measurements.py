"""Review measurements on a realistic notebook (opt-in; prints numbers for the report).

Run with ``GLM_MCP_MEASURE_CORPUS=/path/to/markdown/dir``; skipped otherwise, so the
gate never depends on a local corpus. The same command is run before and after a change.
"""

import json
import os
import time
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr
from test_answer_disconnect import listening

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.sql import one, transaction
from glm.dto import SourceCreate, TokenCreate
from glm.embed import estimate_tokens
from glm.ingest.service import create
from glm.jobs.worker import Worker
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import tokens

CORPUS = os.getenv("GLM_MCP_MEASURE_CORPUS")
pytestmark = pytest.mark.skipif(not CORPUS, reason="set GLM_MCP_MEASURE_CORPUS to measure")
FILES = sorted(Path(CORPUS).glob("*.md")) if CORPUS else []


@pytest.fixture
async def corpus(db: Sandbox, tmp_path: Path, monkeypatch):
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[profiles.slow]\nprovider="fake"\ndelay=0.02\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))
    db.registry.settings.owner_token = SecretStr("measure-owner")
    files = FILES
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        for file in files:
            await create(
                conn,
                SourceCreate(kind="text", title=file.stem, media_type="text/markdown"),
                file.read_bytes(),
            )
    worker = Worker(db.registry)
    for _ in range(50):
        await worker.tick()
        await worker.drain()
        async with db.connection() as conn:
            row = await one(
                conn,
                "select count(*) n from sources where status in ('pending','processing')",
            )
        if row and row["n"] == 0:
            break
    async with db.connection() as conn:
        counts = await one(
            conn,
            "select (select count(*) from sources where status='ready') s,"
            "(select count(*) from chunks where is_current=1) c from dual",
        )
    print("CORPUS", len(files), "files", counts, flush=True)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=path)))
    async with listening(app) as port:
        yield f"http://127.0.0.1:{port}", reader.token


def size(result: types.CallToolResult) -> tuple[int, int]:
    assert not result.isError, result
    text = "".join(c.text for c in result.content if isinstance(c, types.TextContent))
    return len(text), estimate_tokens(text)


async def test_measure_tool_text_and_progress(corpus):
    url, token = corpus
    question = "Joplin 如何同步筆記與附件？"
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=120) as http:
        async with streamable_http_client(url + "/mcp/test", http_client=http) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                table = {}
                first: dict = {}
                for k in (8, 15):
                    result = await session.call_tool("search", {"query": question, "k": k})
                    table[f"search k={k}"] = size(result)
                    if k == 8:
                        first = (result.structuredContent or {})["passages"][0]
                table["read_passage"] = size(
                    await session.call_tool("read_passage", {"chunk_id": first["chunk_id"]})
                )
                table["list_sources"] = size(await session.call_tool("list_sources", {}))
                notifications: list[tuple[float, str | None]] = []

                async def progress(progress: float, total: float | None, message: str | None):
                    notifications.append((progress, message))

                started = time.perf_counter()
                result = await session.call_tool(
                    "ask", {"question": question, "model": "slow"}, progress_callback=progress
                )
                elapsed = time.perf_counter() - started
                table["ask"] = size(result)
    for name, (chars, estimate) in table.items():
        print(f"TOKENS {name}: {chars} chars, {estimate} estimated tokens", flush=True)
    print(f"PROGRESS ask: {len(notifications)} notifications in {elapsed:.1f} s", flush=True)
    print("PROGRESS messages:", json.dumps([m for _, m in notifications][:12], ensure_ascii=False))


async def test_measure_first_streamed_chunk(corpus):
    url, token = corpus
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:
        started = time.perf_counter()
        first_text = None
        frames = 0
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "test:slow",
                "stream": True,
                "messages": [{"role": "user", "content": "Joplin 如何同步筆記與附件？"}],
            },
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if not line.startswith("data: {"):
                    continue
                data = json.loads(line[6:])
                choices = data.get("choices") or []
                if choices and choices[0]["delta"].get("content"):
                    frames += 1
                    if first_text is None:
                        first_text = time.perf_counter() - started
        total = time.perf_counter() - started
    print(
        f"STREAM first text chunk {first_text:.2f} s, complete {total:.2f} s, {frames} text chunks",
        flush=True,
    )
