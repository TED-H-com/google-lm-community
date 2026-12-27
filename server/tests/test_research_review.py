"""Budget, grant and lifecycle regressions on the real Oracle service."""

# ruff: noqa: F811
import asyncio
import os
from collections.abc import AsyncGenerator

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_answer_disconnect import listening
from test_api_exposure import OWNER
from test_federated_search import three_search_notebooks  # noqa: F401
from test_research import QUESTION, ROOT, Corpus

from glm.answer.service import Answers
from glm.answer.settings import AnswerSettings
from glm.api.app import create_app
from glm.api.errors import APIError
from glm.db.sql import execute, transaction
from glm.dto import TokenCreate
from glm.llm.base import Delta, Final, Options, Turn
from glm.llm.fake import FakeModel
from glm.mcp.auth import LOCAL, Access
from glm.mcp.tools import Tools
from glm.research import service
from glm.research.types import ResearchSend, Selection
from glm.retrieve import federated
from glm.store import research, tokens


async def test_queued_timeout_falls_back_to_real_search(
    three_search_notebooks: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, _ = three_search_notebooks
    answers = Answers(
        db.registry, settings=AnswerSettings(answer_concurrency=1, answer_expansion_timeout=8)
    )
    hold = asyncio.Event()
    release = asyncio.Event()
    original = FakeModel.stream
    timed_out = asyncio.Event()

    async def slow(
        self: FakeModel, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        if not system.startswith("Plan a search") and not hold.is_set():
            hold.set()
            await release.wait()
        elif system.startswith("Plan a search") and hold.is_set():
            try:
                await asyncio.sleep(6)
            except asyncio.CancelledError:
                timed_out.set()
                raise
        async for item in original(self, system, turns, options):
            yield item

    monkeypatch.setattr(FakeModel, "stream", slow)
    sent = ResearchSend(content=QUESTION, selection=Selection(notebooks=["test"]))
    first = asyncio.create_task(service.answer(answers, await service.prepare(answers, sent)))
    try:
        await asyncio.wait_for(hold.wait(), 10)
        assert answers.semaphore.locked()
        monkeypatch.setattr(federated, "REQUEST_BUDGET_SECONDS", 1.5)
        second = asyncio.create_task(service.answer(answers, await service.prepare(answers, sent)))
        await asyncio.sleep(1.65)
        assert not second.done()
    finally:
        release.set()
        await first
    for result in (
        await second,
        await service.answer(answers, await service.prepare(answers, sent)),
    ):
        assert result.queries == [QUESTION] and result.citations and result.coverage
        assert not result.coverage.partial and result.coverage.notebooks[0].status == "ok"
    assert timed_out.is_set()


async def test_privileged_and_scoped_mcp(three_search_notebooks: Corpus) -> None:
    db, _, _ = three_search_notebooks
    async with db.connection() as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader"))
    # Configured but unavailable, alongside one removed slug and one ready.
    dsn = (await db.registry.entries())["test"].dsn
    db.path.write_text(
        db.path.read_text()
        + f'\n[databases.offline]\ndsn="{dsn}"\nuser="GLM_OFFLINE"\n'
        + 'password_env="GLM_TEST_RESEARCH_MISSING_PASSWORD"\n'
    )
    with pytest.raises(APIError) as err:
        await Tools(
            Answers(db.registry), {"test": Access("token:writer", "writer", frozenset({"write"}))}
        ).ask_notebooks({})
    assert err.value.problem.status == 403
    tools = Tools(Answers(db.registry), {"test": LOCAL}, stdio=True)
    lone = await tools.ask_notebooks({"question": QUESTION, "notebooks": ["gone"]})
    assert lone["coverage"]["partial"] and lone["coverage"]["notebooks"][0]["notebook"] == "gone"
    async with (
        listening(create_app(registry=db.registry)) as port,
        httpx.AsyncClient(headers=OWNER, timeout=30) as client,
        streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        body = {"question": QUESTION, "notebooks": ["test", "gone", "offline"]}
        result = await session.call_tool("ask_notebooks", body)
        assert not result.isError and result.structuredContent
        coverage = result.structuredContent["coverage"]
        assert coverage["partial"] and coverage["unchecked"] == 0
        assert [(n["notebook"], n["status"]) for n in coverage["notebooks"]] == [
            ("gone", "unavailable"),
            ("offline", "unavailable"),
            ("test", "ok"),
        ]
        client.headers["Authorization"] = f"Bearer {reader.token}"
        restricted = await session.call_tool("ask_notebooks", body)
        assert restricted.structuredContent
        assert [n["notebook"] for n in restricted.structuredContent["coverage"]["notebooks"]] == [
            "test"
        ]


async def test_no_eligible_or_invalid_profile_cannot_create(
    three_search_notebooks: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, _ = three_search_notebooks

    async def cli(*args: str) -> tuple[int | None, str]:
        proc = await asyncio.create_subprocess_exec(
            "uv",
            "run",
            "--no-sync",
            "glm",
            "research",
            "ask",
            QUESTION,
            "--store",
            "third",
            *args,
            env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 45)
        return proc.returncode, out.decode()

    assert (await cli("--model", "missing"))[0] != 0
    async with db.registry.connection("third") as conn:
        assert not (await research.listing(conn, 50, None)).items
    config = db.path.read_text()
    for slug in ("test", "second", "third"):
        config = config.replace(
            f"[databases.{slug}]", f'[databases.{slug}]\nfederation="on_request"'
        )
    db.path.write_text(config)
    assert (await cli())[0] != 0
    async with db.registry.connection("third") as conn:
        assert not (await research.listing(conn, 50, None)).items
    code, printed = await cli("-n", "second")
    async with db.registry.connection("third") as conn:
        thread = (await research.listing(conn, 50, None)).items[0]
    assert code == 0 and thread.id in printed
    original = FakeModel.stream
    calls = []

    async def record(
        self: FakeModel, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        calls.append(system)
        async for item in original(self, system, turns, options):
            yield item

    monkeypatch.setattr(FakeModel, "stream", record)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url="http://test",
        headers=OWNER,
    ) as client:
        body = {"question": QUESTION, "stream": False}
        assert (await client.post("/api/v1/ask", json=body)).status_code == 422
        assert not calls
        allowed = await client.post("/api/v1/ask", json={**body, "scope": "all"})
        assert allowed.json()["citations"] and len(calls) == 2


async def test_nonstream_interrupted_returns_conflict(
    three_search_notebooks: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, _ = three_search_notebooks
    original = FakeModel.stream

    async def expire(
        self: FakeModel, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        if not system.startswith("Plan a search"):
            async with db.registry.connection("third") as conn, transaction(conn):
                await execute(
                    conn,
                    "update research_messages set generation_deadline=systimestamp"
                    "-interval '1' minute where status='streaming'",
                )
        async for item in original(self, system, turns, options):
            yield item

    monkeypatch.setattr(FakeModel, "stream", expire)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url="http://test",
        headers=OWNER,
    ) as client:
        thread = (await client.post(ROOT, json={"title": "expiry"})).json()["id"]
        result = await client.post(
            f"{ROOT}/{thread}/messages", json={"content": QUESTION, "stream": False}
        )
        assert result.status_code == 409 and result.json()["code"] == "interrupted"
