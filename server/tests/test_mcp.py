"""Real Oracle + official SDK clients, across an actual socket and a child stdio process."""

import asyncio
import json
import os
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import Sandbox
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp_support import drop_own_schema
from openai import AsyncOpenAI, AuthenticationError, NotFoundError
from pydantic import AnyUrl, SecretStr

from glm.answer.prompt import SYSTEM
from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate, TokenCreate
from glm.ingest.service import create
from glm.jobs.worker import Worker
from glm.llm.base import Delta, Final, Options, Turn
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import audit, chat, tokens

TEXT = (
    "無關開頭😀𠮷。太陽能板使用日光發電。陰天發電量下降。\n\n"
    "Solar panels turn sunlight into electricity."
)


class ObservedModel(FakeModel):
    def __init__(self, delay: float) -> None:
        super().__init__(delay=delay)
        self.started = asyncio.Event()
        self.closed = asyncio.Event()

    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        self.started.set()
        try:
            async for event in super().stream(system, turns, options):
                yield event
        finally:
            self.closed.set()


@pytest.fixture
async def external(db: Sandbox, tmp_path: Path, monkeypatch):
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n[profiles.slow]\nprovi'
        'der="fake"\ndelay=0.1\n[defaults]\nchat="fake"\nfast="fake"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))
    monkeypatch.setenv("GLM_MCP_PAGE_SIZE", "1")
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebooks.example")
    db.registry.settings.owner_token = SecretStr("test-owner")
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        writer = await tokens.create(conn, TokenCreate(name="writer", scopes=["read", "write"]))
        first = await create(
            conn,
            SourceCreate(kind="text", title="能源研究", media_type="text/markdown"),
            TEXT.encode(),
        )
        await create(
            conn,
            SourceCreate(
                kind="note", title="Derived", provenance="derived", media_type="text/markdown"
            ),
            (TEXT + "衍生摘要").encode(),
        )
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    app = create_app(registry=db.registry)
    profiles = Profiles(ModelSettings(models_file=path))
    app.state.answers = Answers(db.registry, profiles)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        yield (
            db,
            app,
            f"http://127.0.0.1:{sock.getsockname()[1]}",
            reader,
            writer,
            first["source"]["id"],
        )
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@asynccontextmanager
async def http_session(url: str, token: str):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, client_info=types.Implementation(name="SDK integration", version="1")
            ) as session:
                await session.initialize()
                yield session


def content(result):
    assert not result.isError, result
    assert result.structuredContent is not None
    text = result.content[0].text
    # Text is written for a model: no JSON dump, no passage ids, no scores.
    assert text and not text.lstrip().startswith("{")
    assert "chunk_id" not in text and '"score"' not in text
    return result.structuredContent


def text_of(result) -> str:
    return result.content[0].text


async def exercise(session: ClientSession, source_id: str, *, stdio: bool = False):
    listing = await session.list_tools()
    assert len(listing.tools) == 10
    for tool in listing.tools:
        assert tool.description and tool.inputSchema and tool.outputSchema
        assert all(v.get("description") for v in tool.inputSchema["properties"].values())
    found = await session.call_tool("search", {"query": "太陽能板"})
    hits = content(found)["passages"]
    assert hits and all(h["provenance"] == "original" for h in hits)
    first = hits[0]
    assert (
        f"source_id={first['source_id']} version={first['version']} "
        f"start={first['char_start']} end={first['char_end']}"
    ) in text_of(found)
    assert first["text"].strip() in text_of(found) and "能源研究" in text_of(found)
    ranged = await session.call_tool(
        "read_passage",
        {
            "source_id": first["source_id"],
            "version": first["version"],
            "start": first["char_start"] + 1,
            "end": first["char_start"] + 3,
        },
    )
    assert content(ranged)["text"] == TEXT[first["char_start"] + 1 : first["char_start"] + 3]
    assert content(ranged)["passages"][0]["chunk_id"] == first["chunk_id"]
    assert any(
        h["provenance"] == "derived"
        for h in content(
            await session.call_tool("search", {"query": "太陽能板", "include_derived": True})
        )["passages"]
    )
    chunk = content(
        await session.call_tool("read_passage", {"chunk_id": hits[0]["chunk_id"], "neighbors": 1})
    )["passages"][0]
    page = content(
        await session.call_tool("read_source", {"source_id": source_id, "offset": 0, "limit": 7})
    )
    assert page["text"] == TEXT[:7] and page["next_offset"] == 7
    next_page = content(
        await session.call_tool(
            "read_source", {"source_id": source_id, "offset": 7, "version": page["version"]}
        )
    )
    assert page["text"] + next_page["text"] == TEXT
    assert chunk["text"] == TEXT[chunk["char_start"] : chunk["char_end"]]
    for name in ["get_source", "source_status"]:
        assert content(await session.call_tool(name, {"source_id": source_id}))["status"] == "ready"
    page = content(await session.call_tool("list_sources", {"limit": 1}))
    assert page["next_cursor"]
    second = content(
        await session.call_tool("list_sources", {"limit": 1, "cursor": page["next_cursor"]})
    )
    assert second["items"][0]["id"] != page["items"][0]["id"]
    info = content(await session.call_tool("notebook_info", {}))
    assert info["source_counts"]["ready"] == 2 and info["storage_bytes"] > 0
    notifications = []

    async def notify(progress: float, total: float | None, message: str | None):
        notifications.append(message)

    asked = await session.call_tool("ask", {"question": "太陽能板"}, progress_callback=notify)
    answer = content(asked)
    assert answer["citations"] and "[1]" in answer["answer"] and notifications
    # One notification per stage (planning may be skipped), in the question's language.
    assert notifications[-1].startswith("正在撰寫") and len(notifications) <= 4, notifications
    assert "正在搜尋筆記本" in notifications
    assert f"source_id={answer['citations'][0]['source_id']}" in text_of(asked)
    assert answer["provenance"] == "derived"
    for c in answer["citations"]:
        if c["source_id"] == source_id:
            assert c["quote"] == TEXT[c["char_start"] : c["char_end"]]
    resources = await session.list_resources()
    assert len(resources.resources) == 1 and resources.nextCursor
    next_resources = await session.list_resources(cursor=resources.nextCursor)
    assert len(next_resources.resources) == 1
    resource = await session.read_resource(resources.resources[0].uri)
    assert isinstance(resource.contents[0], types.TextResourceContents)
    assert json.loads(resource.contents[0].text)["text"]
    templates = await session.list_resource_templates()
    assert len(templates.resourceTemplates) == 3
    stable = await session.read_resource(
        AnyUrl(
            f"glm://test/passages/{first['source_id']}/{first['version']}/"
            f"{first['char_start']}-{first['char_end']}"
        )
    )
    assert isinstance(stable.contents[0], types.TextResourceContents)
    assert json.loads(stable.contents[0].text)["text"] == first["text"]
    assert len((await session.list_prompts()).prompts) == 3
    assert (await session.get_prompt("answer", {"question": "太陽能板"})).messages
    for name, args in [
        ("unknown", {}),
        ("get_source", {"source_id": "missing"}),
        ("read_source", {"source_id": source_id, "offset": -1}),
        ("add_source", {"file_path": "../../etc/passwd"}),
    ]:
        assert (await session.call_tool(name, args)).isError
    added = content(
        await session.call_tool("add_source", {"text": "模型整理的能源內容", "title": "Agent text"})
    )
    assert added["status"] == "pending" and added["provenance"] == "derived"
    note = content(
        await session.call_tool("add_note", {"body": "另一篇模型筆記", "title": "Agent note"})
    )
    assert note["provenance"] == "derived"
    concurrent = await asyncio.gather(
        *(session.call_tool("search", {"query": "太陽能板"}) for _ in range(3))
    )
    assert all(not r.isError for r in concurrent)
    return answer


async def test_mcp_http_every_tool(external):
    db, _, url, _, writer, source_id = external
    async with http_session(url + "/mcp/test", writer.token) as session:
        await exercise(session, source_id)
    async with db.connection() as conn:
        entries = (await audit.list_entries(conn)).items
        writes = [e for e in entries if e.action.startswith("mcp.add")]
        assert len(writes) == 2
        assert all(
            e.detail["token_name"] == "writer" and e.detail["client_name"] == "SDK integration"
            for e in writes
        )
        assert not (await chat.list_threads(conn)).items


async def test_mcp_stdio_every_tool(external, tmp_path: Path, monkeypatch):
    db, _, _, _, _, source_id = external
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_MCP_FILE_ROOT", str(tmp_path))
    (tmp_path / "local.txt").write_text("Human local material")
    env = {k: v for k, v in os.environ.items() if k.startswith("GLM_")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from glm.cli.main import app; app()", "mcp", "--notebook", "test"],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(
            read, write, client_info=types.Implementation(name="stdio SDK", version="1")
        ) as session:
            await session.initialize()
            await exercise(session, source_id, stdio=True)
            local = content(await session.call_tool("add_source", {"file_path": "local.txt"}))
            assert local["provenance"] == "original"
            (tmp_path / "link").symlink_to(tmp_path / "local.txt")
            assert (await session.call_tool("add_source", {"file_path": "link"})).isError


async def test_mcp_scope_and_pagination(external):
    _, _, url, reader, _, _ = external
    async with http_session(url + "/mcp", reader.token) as session:
        names = {t.name for t in (await session.list_tools()).tools}
        assert "list_notebooks" in names and "add_note" not in names and "add_source" not in names
        assert (
            content(await session.call_tool("list_notebooks", {}))["notebooks"][0]["slug"] == "test"
        )
        assert content(
            await session.call_tool("ask", {"notebook": "test", "question": "太陽能板"})
        )["citations"]
        assert (
            await session.call_tool("add_note", {"notebook": "test", "title": "no", "body": "no"})
        ).isError
        assert (await session.call_tool("search", {"notebook": "other", "query": "no"})).isError


async def test_mcp_validation_error_does_not_echo_exception(external, monkeypatch, caplog):
    from glm.mcp.tools import Tools

    marker = "PRIVATE_SYNTHETIC_MCP_ERROR"

    async def fail(*args, **kwargs):
        raise ValueError(marker)

    monkeypatch.setattr(Tools, "call", fail)
    _, _, url, reader, _, _ = external
    async with http_session(url + "/mcp", reader.token) as session:
        response = await session.call_tool("search", {"notebook": "test", "query": "test"})
    assert response.isError
    assert marker not in str(response.structuredContent)
    assert marker in caplog.text


async def test_openai_official_client(external):
    db, _, url, reader, writer, _ = external
    async with AsyncOpenAI(base_url=url + "/v1", api_key=reader.token, max_retries=0) as client:
        assert {m.id for m in (await client.models.list()).data} == {
            "test",
            "test:fake",
            "test:slow",
        }
        result = await client.chat.completions.create(
            model="test", messages=[{"role": "user", "content": "太陽能板"}]
        )
        assert result.choices[0].message.content and "[1]" in result.choices[0].message.content
        assert (result.choices[0].message.model_extra or {})["glm_citations"]
        text = result.choices[0].message.content
        # Links use the stable address (source, version, range), never a passage id.
        assert "https://notebooks.example/n/test/passage?source=" in text
        assert "&version=1&start=" in text and "chunk_id" not in text
        stream = await client.chat.completions.create(
            model="test",
            messages=[{"role": "user", "content": "太陽能板"}],
            stream=True,
            stream_options={"include_usage": True},
        )
        chunks = [c async for c in stream]
        assert (
            chunks[-1].choices == [] and chunks[-1].usage and chunks[-1].usage.prompt_tokens == 100
        )
        streamed = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
        # Text streams as it is written, and adds up to exactly the non-streamed content.
        assert streamed == text
        assert sum(1 for c in chunks if c.choices and c.choices[0].delta.content) > 3
        with pytest.raises(AuthenticationError):
            await client.chat.completions.create(
                model="absent", messages=[{"role": "user", "content": "hi"}]
            )
    async with AsyncOpenAI(base_url=url + "/v1", api_key="test-owner", max_retries=0) as client:
        with pytest.raises(NotFoundError):
            await client.chat.completions.create(
                model="absent", messages=[{"role": "user", "content": "hi"}]
            )
    async with db.connection() as conn:
        assert not (await chat.list_threads(conn)).items
    async with AsyncOpenAI(base_url=url + "/v1", api_key="wrong", max_retries=0) as client:
        with pytest.raises(AuthenticationError):
            await client.models.list()
    async with AsyncOpenAI(base_url=url + "/v1", api_key=writer.token, max_retries=0) as client:
        for question in ("太陽能板", "陰天呢？"):
            result = await client.chat.completions.create(
                model="test",
                user="joplin-conversation",
                messages=[{"role": "user", "content": question}],
            )
            assert (result.choices[0].message.model_extra or {})["glm_citations"]
    async with db.connection() as conn:
        threads = (await chat.list_threads(conn)).items
        assert len(threads) == 1 and threads[0].message_count == 4


async def test_joplin_fallback_connect_and_utility(external):
    db, app, url, _, writer, _ = external
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer " + writer.token}
    ) as client:
        response = await client.post("/v1/responses", json={"model": "test", "input": "太陽能板"})
        assert response.status_code == 404
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test",
                "messages": [
                    {"role": "system", "content": "Use the current note as context."},
                    {"role": "user", "content": "太陽能板"},
                ],
                "stream": False,
                "temperature": 0.5,
                "max_tokens": 2000,
                "tools": [],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["glm_citations"]
        help = await client.get("/api/v1/notebooks/test/connect")
        assert help.status_code == 200 and help.headers["cache-control"] == "no-store"
        assert writer.token not in help.text and "<YOUR_NOTEBOOK_TOKEN>" in help.text
        assert len(help.json()["recipes"]) == 6
        embedded = await client.get(
            "/api/v1/notebooks/test/connect", headers={"X-GLM-Connect-Token": writer.token}
        )
        assert writer.token in embedded.text
        title = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test",
                "user": "title-background",
                "messages": [
                    {
                        "role": "user",
                        "content": "Generate a short title for this conversation: solar panels",
                    }
                ],
            },
        )
        assert title.status_code == 200, title.text
        assert not title.json()["choices"][0]["message"]["glm_citations"]
    async with db.connection() as conn:
        assert not (await chat.list_threads(conn)).items
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from glm.cli.main import app; app()",
        "connect",
        "test",
        "--client",
        "joplin",
        "--language",
        "zh-Hant",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, stderr.decode()
    assert "Joplin 助理" in stdout.decode()
    assert "Model: test" in stdout.decode() and writer.token not in stdout.decode()


async def test_openai_disconnect(external, monkeypatch):
    db, app, url, _, writer, _ = external
    slow = ObservedModel(delay=0.1)
    monkeypatch.setattr(app.state.answers.profiles, "build", lambda _: slow)
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer " + writer.token}
    ) as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "test",
                "user": "cancel",
                "messages": [{"role": "user", "content": "太陽能板"}],
                "stream": True,
            },
        ) as response:
            assert response.status_code == 200
            await asyncio.wait_for(slow.started.wait(), 5)
        await asyncio.wait_for(slow.closed.wait(), 5)
        assert slow.cancelled
        async with asyncio.timeout(5):
            while True:
                async with db.connection() as conn:
                    row = await one(conn, "select status from messages where role='assistant'")
                if row and row["status"] == "cancelled":
                    break
                await asyncio.sleep(0.02)


async def test_mcp_http_disconnect(external, monkeypatch):
    _, app, url, reader, _, _ = external
    slow = ObservedModel(delay=0.1)
    monkeypatch.setattr(app.state.answers.profiles, "build", lambda _: slow)
    async with http_session(url + "/mcp/test", reader.token) as session:
        pending = asyncio.create_task(session.call_tool("ask", {"question": "太陽能板"}))
        await asyncio.wait_for(slow.started.wait(), 5)
        # Closing the SDK transport cancels its live POST/SSE connection.
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    await asyncio.wait_for(slow.closed.wait(), 5)
    assert slow.cancelled


async def test_mcp_stdio_cancel_and_readonly(external):
    db, _, _, _, _, _ = external
    env = {k: v for k, v in os.environ.items() if k.startswith("GLM_")}
    env["GLM_DATABASES_FILE"] = str(db.path)
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            "from glm.cli.main import app; app()",
            "mcp",
            "--notebook",
            "test",
            "--read-only",
        ],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert "add_note" not in {t.name for t in (await session.list_tools()).tools}
            generating = asyncio.Event()

            async def progress(progress: float, total: float | None, message: str | None):
                if message and message.startswith("正在撰寫"):
                    generating.set()

            pending = asyncio.create_task(
                session.call_tool(
                    "ask", {"question": "太陽能板", "model": "slow"}, progress_callback=progress
                )
            )
            await asyncio.wait_for(generating.wait(), 5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await session.send_notification(
                types.ClientNotification(
                    types.CancelledNotification(
                        params=types.CancelledNotificationParams(
                            requestId=session._request_id - 1, reason="Test cancellation"
                        )
                    )
                )
            )
            # Protocol cancellation must leave the process usable.
            assert content(await session.call_tool("notebook_info", {}))["notebook"] == "test"


async def test_external_history_threads_utility_and_errors(external, monkeypatch):
    db, app, url, reader, writer, source_id = external
    model = FakeModel()
    monkeypatch.setattr(app.state.answers.profiles, "build", lambda _: model)
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer " + writer.token}
    ) as client:
        history = [
            {"role": "user", "content": "太陽能板"},
            {"role": "assistant", "content": "太陽能板使用日光發電。"},
        ]
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test",
                "user": "persist-history",
                "messages": [
                    {"role": "system", "content": "Be concise; never remove citations."},
                    *history,
                    {"role": "user", "content": "陰天呢？"},
                ],
            },
        )
        assert response.status_code == 200, response.text
        tid = response.headers["x-glm-thread"]
        assert any(
            "Be concise" in system and system.startswith(SYSTEM) for system, _ in model.calls
        )
        assert any(
            any(t.content == history[1]["content"] for t in turns) for _, turns in model.calls
        )
        response = await client.post(
            "/v1/chat/completions",
            headers={"X-GLM-Thread": tid},
            json={"model": "test", "messages": [{"role": "user", "content": "太陽能板"}]},
        )
        assert response.status_code == 200
        readonly = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer " + reader.token},
            json={
                "model": "test",
                "user": "no",
                "messages": [{"role": "user", "content": "太陽能板"}],
            },
        )
        assert readonly.status_code == 403
        for body in (
            {},
            {"model": "test:unknown", "messages": [{"role": "user", "content": "hi"}]},
            {
                "model": "test",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "https://example.org"}}
                        ],
                    }
                ],
            },
        ):
            invalid = await client.post("/v1/chat/completions", json=body)
            assert invalid.status_code in {400, 404} and "error" in invalid.json()
        missing = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test",
                "messages": [{"role": "user", "content": "unfindable question about penguins"}],
            },
        )
        assert "Evidence: none" in missing.json()["choices"][0]["message"]["content"]

        async def no_retrieval(*args, **kwargs):
            raise AssertionError("Utility prompts must never retrieve")

        monkeypatch.setattr(app.state.answers, "context", no_retrieval)
        title = await client.post(
            "/v1/chat/completions",
            json={
                "model": "test",
                "user": "utility-ignored",
                "messages": [
                    {
                        "role": "user",
                        "content": "Generate tags for this conversation about solar panels",
                    }
                ],
            },
        )
        assert title.status_code == 200 and "x-glm-thread" not in title.headers
    async with db.connection() as conn:
        threads = (await chat.list_threads(conn)).items
        assert len(threads) == 1 and threads[0].message_count == 6
        from glm.db.sql import rows

        messages = await rows(conn, "select metadata from messages where role='assistant'")
        assert all(m["metadata"]["provenance"] == "derived" for m in messages)


async def test_two_notebooks_and_token_isolation(external, monkeypatch):
    import secrets

    from conftest import admin_args

    from glm.db.lifecycle import bootstrap, initialize
    from glm.db.registry import DatabaseConfig

    db, _, url, reader, _, _ = external
    username = "GLMT_" + secrets.token_hex(12).upper()
    password_env = "GLM_MCP_SECOND_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(password_env, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=admin_args()["dsn"], user=username, password_env=password_env)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])
    original = db.path.read_text()
    try:
        db.path.write_text(
            original + f'\n[databases.second]\ndsn="{config.dsn}"\nuser="{username}"\n'
            f'password_env="{password_env}"\n'
        )
        await initialize(db.registry, "second", "Second notebook", "fake")
        async with http_session(url + "/mcp", "test-owner") as session:
            assert len(content(await session.call_tool("list_notebooks", {}))["notebooks"]) == 2
            results = await asyncio.gather(
                *(session.call_tool("notebook_info", {"notebook": s}) for s in ["test", "second"])
            )
            assert {content(r)["notebook"] for r in results} == {"test", "second"}
        async with http_session(url + "/mcp", reader.token) as session:
            assert len(content(await session.call_tool("list_notebooks", {}))["notebooks"]) == 1
            assert (await session.call_tool("notebook_info", {"notebook": "second"})).isError
        async with httpx.AsyncClient(
            base_url=url, headers={"Authorization": "Bearer " + reader.token}
        ) as client:
            assert all(
                m["id"].startswith("test") for m in (await client.get("/v1/models")).json()["data"]
            )
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()  # Join retired-pool closure before dropping its schema.
        await drop_own_schema(username)


async def test_source_queue_resources_versions_and_auth(external, tmp_path: Path, monkeypatch):
    from glm.mcp.tools import read_local
    from glm.store import sources

    db, _, url, reader, writer, source_id = external
    async with http_session(url + "/mcp/test", writer.token) as session:
        note = content(
            await session.call_tool("add_note", {"title": "新筆記", "body": "新的衍生能源筆記"})
        )
        worker = Worker(db.registry)
        await worker.tick()
        await worker.drain()
        assert (
            content(await session.call_tool("source_status", {"source_id": note["source_id"]}))[
                "status"
            ]
            == "ready"
        )
        web = content(
            await session.call_tool("add_source", {"url": "https://example.org/research"})
        )
        assert web["status"] == "pending" and web["provenance"] == "original"
        assert web["job"]["kind"] == "source.ingest"
        page = await session.read_resource(AnyUrl(f"glm://test/sources/{source_id}?limit=7"))
        assert isinstance(page.contents[0], types.TextResourceContents)
        data = json.loads(page.contents[0].text)
        assert data["text"] == TEXT[:7] and "offset=7" in data["next_uri"]
        page = await session.read_resource(AnyUrl(data["next_uri"]))
        assert isinstance(page.contents[0], types.TextResourceContents)
        assert json.loads(page.contents[0].text)["text"] == TEXT[7:14]
        chunk = content(
            await session.call_tool("search", {"query": "太陽能板", "source_ids": [source_id]})
        )["passages"][0]
        async with httpx.AsyncClient(
            base_url=url, headers={"Authorization": "Bearer " + reader.token}
        ) as client:
            response = await client.get(
                f"/api/v1/notebooks/test/connect/passages/{chunk['chunk_id']}"
            )
            assert (
                response.status_code == 200
                and response.json()["passages"][0]["text"] == chunk["text"]
            )
        async with db.connection() as conn, transaction(conn):
            await sources.soft_delete(conn, source_id)
        assert (await session.call_tool("read_passage", {"chunk_id": chunk["chunk_id"]})).isError
        assert (await session.call_tool("read_source", {"source_id": source_id})).isError
    async with httpx.AsyncClient(base_url=url) as client:
        assert (await client.post("/mcp/test", json={})).status_code == 401
        unknown = await client.get("/v1/unknown")
        assert unknown.status_code == 404 and "error" in unknown.json()
        blocked = await client.post(
            "/mcp/test",
            headers={
                "Authorization": "Bearer " + reader.token,
                "Origin": "https://hostile.example",
            },
            json={},
        )
        assert blocked.status_code == 403
    directory = tmp_path / "import"
    directory.mkdir()
    (directory / "fifo").touch()
    (directory / "fifo").unlink()
    os.mkfifo(directory / "fifo")
    for hostile in ["../secret", "/etc/passwd", "fifo", "a/../../b", "a\\b"]:
        with pytest.raises((ValueError, OSError)):
            await asyncio.to_thread(read_local, hostile, directory)


async def test_search_expand_and_bounded_source_pages(external, monkeypatch):
    from glm.store import ingestion

    db, _, url, reader, writer, _ = external
    long_text = "".join(f"段落{i} 😀 paragraph {i} 𠮷.\n\n" for i in range(6000))
    async with db.connection() as conn, transaction(conn):
        made = await create(
            conn,
            SourceCreate(kind="text", title="Long", media_type="text/markdown"),
            long_text.encode(),
        )
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    big = made["source"]["id"]

    async def whole_text(*args, **kwargs):
        raise AssertionError("read_source must not load the whole text")

    monkeypatch.setattr(ingestion, "version", whole_text)
    async with http_session(url + "/mcp/test", reader.token) as session:
        expanded = await session.call_tool("search", {"query": "太陽能板", "expand": True})
        value = content(expanded)
        assert len(value["queries"]) == 2 and value["planning"]["status"] == "expanded"
        assert "Searched:" in text_of(expanded)
        first = content(await session.call_tool("read_source", {"source_id": big, "limit": 50}))
        total = first["total_chars"]
        assert total > 150_000 and first["next_offset"] == 50
        assert "More follows: read_source" in text_of(
            await session.call_tool("read_source", {"source_id": big, "limit": 50})
        )
        offset = total - 70
        last = await session.call_tool(
            "read_source",
            {"source_id": big, "offset": offset, "limit": 1000, "version": first["version"]},
        )
        tail = content(last)
        assert tail["next_offset"] is None and tail["char_end"] == total
        assert len(tail["text"]) == 70 and "End of source." in text_of(last)
        async with db.connection() as conn:
            from glm.db.sql import one as fetch

            row = await fetch(
                conn,
                "select text_content t from source_versions where source_id=:s",
                {"s": big},
            )
        stored = row["t"] if row else ""
        assert tail["text"] == stored[offset:]
        middle = content(
            await session.call_tool(
                "read_source", {"source_id": big, "offset": 120_001, "limit": 333}
            )
        )
        assert middle["text"] == stored[120_001:120_334]


async def test_mark_derived_labels_a_message_with_no_provenance(conn) -> None:
    """C1b: Oracle treats '' as null, so a missing provenance must still be labelled."""
    from glm.dto import new_id
    from glm.store import mcp as mcp_store

    thread = await chat.create_thread(conn, "C1b")
    message_id = new_id()
    await execute(
        conn,
        """insert into messages(id,thread_id,role,content,status,metadata)
        values(:id,:thread,'assistant',:content,'completed',:metadata)""",
        {
            "id": message_id,
            "thread": thread.id,
            "content": "partial answer",
            "metadata": {"model": None, "kept": True},
        },
    )
    before = await one(
        conn,
        """select json_value(metadata,'$.provenance') prov,
        coalesce(json_value(metadata,'$.provenance'),'') coalesced
        from messages where id=:id""",
        {"id": message_id},
    )
    assert before == {"prov": None, "coalesced": None}
    await mcp_store.mark_derived(conn, message_id)
    row = await one(conn, "select metadata from messages where id=:id", {"id": message_id})
    assert row is not None
    stored = row["metadata"]
    assert stored["provenance"] == "derived"
    assert stored["kept"] is True
    assert stored.get("model") is None


async def test_mark_derived_keeps_nested_metadata_readable(conn) -> None:
    from glm.dto import new_id
    from glm.store import mcp as mcp_store

    thread = await chat.create_thread(conn, "C1c")
    message_id = new_id()
    model = {"profile": "fake", "provider": "fake", "model": "fake"}
    await execute(
        conn,
        """insert into messages(id,thread_id,role,content,status,metadata)
        values(:id,:thread,'assistant',:content,'completed',:metadata)""",
        {
            "id": message_id,
            "thread": thread.id,
            "content": "partial answer",
            "metadata": {"provenance": None, "model": model},
        },
    )
    before = await chat.get_message(conn, message_id)
    assert before.model is not None and before.model.model_dump() == model

    await mcp_store.mark_derived(conn, message_id)

    message = await chat.get_message(conn, message_id)
    assert message.provenance == "derived"
    assert message.model is not None and message.model.model_dump() == model
    row = await one(conn, "select metadata from messages where id=:id", {"id": message_id})
    assert row is not None and row["metadata"]["provenance"] == "derived"
