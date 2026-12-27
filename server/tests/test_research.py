"""Owner research storage and stateless asks against isolated real Oracle schemas."""

# ruff: noqa: F811
import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

import httpx
import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_answer_disconnect import listening
from test_api_exposure import OWNER
from test_federated_search import three_search_notebooks  # noqa: F401

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db.sql import execute, one, transaction
from glm.dto import SourcePatch, TokenCreate
from glm.ingest import service as ingest
from glm.llm.base import Delta, Final, Options, Turn
from glm.llm.fake import FakeModel
from glm.research import service
from glm.research.types import CreateResearch, ResearchSend, Selection
from glm.store import research, sources, tokens

ROOT = "/api/v1/notebooks/third/research/threads"
QUESTION = "太陽能板電池儲能系統 Solar battery"
SELECTION = {"notebooks": ["test", "second"]}
type Corpus = tuple[Sandbox, Path, dict[str, str]]


async def test_owner_history_lifecycle(three_search_notebooks: Corpus) -> None:
    db, _, ids = three_search_notebooks
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=OWNER
    ) as client:
        created = await client.post(ROOT, json={"title": "能源研究", "selection": SELECTION})
        assert created.status_code == 201, created.text
        path = ROOT + "/" + created.json()["id"]
        assert (await client.get(ROOT)).json()["items"] == [created.json()]
        sent = await client.post(path + "/messages", json={"content": QUESTION})
        assert sent.status_code == 200, sent.text
        assert sent.headers["cache-control"] == "no-store"
        events = [
            (e.splitlines()[0][7:], json.loads(e.splitlines()[1][6:]))
            for e in sent.text.strip().split("\n\n")
            if e.startswith("event:")
        ]
        assert events[-1][0] == "message.completed", sent.text
        trace = next(data for name, data in events if name == "retrieval")
        assert len(trace["queries"]) == 2
        assert {p["notebook"] for p in trace["passages"]} == {"second", "test"}
        message = events[-1][1]["message"]
        assert message["provenance"] == "derived" and message["evidence"] == "partial"
        assert {c["notebook"] for c in message["citations"]} == {"test", "second"}
        assert not message["coverage"]["partial"]
        for c in message["citations"]:
            assert c["source_id"] == ids[c["notebook"]]
            url = f"/api/v1/notebooks/{c['notebook']}/sources/{c['source_id']}/content"
            params = {
                "start": c["char_start"],
                "end": c["char_end"],
                "version": c["version"],
                "expected_notebook_id": c["notebook_id"],
            }
            live = await client.get(url, params=params)
            assert live.json()["text"] == c["quote"]
            params["expected_notebook_id"] = created.json()["id"]
            mismatch = await client.get(url, params=params)
            assert (
                mismatch.status_code == 409
                and mismatch.json()["code"] == "notebook_identity_mismatch"
            )
        for slug in ("test", "second", "third"):
            assert not (await client.get(f"/api/v1/notebooks/{slug}/threads")).json()["items"]
        purge = await client.delete(f"/api/v1/notebooks/second/sources/{ids['second']}?purge=true")
        assert purge.status_code == 204
        follow = await client.post(
            path + "/messages", json={"content": "那它的風力呢？", "stream": False}
        )
        assert follow.status_code == 200, follow.text
        assert QUESTION in follow.json()["queries"][0]
        assert all(c["source_id"] != ids["second"] for c in follow.json()["citations"])
        second = await client.get(path + "/messages?limit=2")
        assert second.json()["items"][1] == message
        last = await client.get(path + "/messages", params={"cursor": second.json()["next_cursor"]})
        assert last.json()["items"][1] == follow.json()
        download = await client.get(path + "/export")
        assert "風力發電" in download.text and ids["second"] in download.text
        assert (await client.patch(path, json={"title": "新名稱"})).json()["title"] == "新名稱"
        assert (await client.delete(path + "/messages/" + message["id"])).status_code == 204
        assert ids["second"] not in (await client.get(path + "/export")).text
        assert (await client.delete(path)).status_code == 204
        assert (await client.get(path + "/messages")).status_code == 404
        async with db.registry.connection("third") as conn:
            assert not await one(conn, "select id from research_messages")
            audit = await one(conn, "select detail from audit_log where action='research.ask'")
            assert audit and "second" not in str(audit)


async def test_stateless_grants_and_owner_boundary(three_search_notebooks: Corpus) -> None:
    db, _, ids = three_search_notebooks
    app = create_app(registry=db.registry)
    async with db.registry.connection("third") as conn, transaction(conn):
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read", "write"]))
        publisher = await tokens.create(
            conn, TokenCreate(name="publisher", scopes=["ingest"], producer="fixture")
        )
        thread = await research.create(
            conn, CreateResearch(title="private", selection=Selection.model_validate(SELECTION))
        )
    path = ROOT + "/" + thread.id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        saved = await client.post(
            path + "/messages", headers=OWNER, json={"content": QUESTION, "stream": False}
        )
        assert saved.status_code == 200, saved.text
        client.headers.update({"Authorization": f"Bearer {reader.token}"})
        for suffix in (
            "",
            "/" + thread.id,
            "/" + thread.id + "/messages",
            "/" + thread.id + "/export",
        ):
            denied = await client.get(ROOT + suffix)
            assert denied.status_code in (401, 403)
        assert (await client.post(path + "/messages", json={"content": "read"})).status_code in (
            401,
            403,
        )
        assert (await client.get("/api/v1/notebooks/third/threads/" + thread.id)).status_code == 404
        body = {"question": QUESTION, "stream": False}
        filtered = await client.post("/api/v1/ask", json=body)
        assert filtered.status_code == 200, filtered.text
        assert {c["source_id"] for c in filtered.json()["citations"]} == {ids["third"]}
        assert ids["second"] not in filtered.text
        assert (await client.post("/api/v1/ask", json={**body, **SELECTION})).status_code == 403
        assert (await client.post("/api/v1/ask", json={**body, "notebooks": []})).status_code == 422
        assert (
            await client.post(
                "/api/v1/ask", json={**body, "history": [{"role": "system", "content": "x"}]}
            )
        ).status_code == 422
        assert (
            await client.get(f"/api/v1/notebooks/second/sources/{ids['second']}/content")
        ).status_code == 401
        partial = await client.post(
            "/api/v1/ask", headers=OWNER, json={**body, "notebooks": ["test", "absent"]}
        )
        assert partial.status_code == 200
        assert partial.json()["coverage"]["partial"]
        assert partial.json()["warning_details"][0]["code"] == "incomplete_coverage"
        assert partial.json()["citations"][0]["notebook"] == "test"
        refused = await client.post(
            "/api/v1/ask", headers={"Authorization": f"Bearer {publisher.token}"}, json=body
        )
        assert refused.status_code == 403
        assert (await client.get(path, headers=OWNER)).json()["message_count"] == 2
        assert (await client.get("/api/v1/notebooks/test/research/threads", headers=OWNER)).json()[
            "items"
        ] == []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers={"X-GLM-Request": "1"},
    ) as browser:
        signed = await browser.post(
            "/api/v1/session", json={"token": reader.token, "notebook": "third"}
        )
        assert signed.status_code == 200
        assert (await browser.get(path + "/messages")).status_code == 403
        assert (await browser.delete(path)).status_code == 403
        assert (await browser.post(ROOT, json={"title": "blocked"})).status_code == 403
    await app.state.token_usage.close()


async def test_cancel_busy_recovery(three_search_notebooks: Corpus) -> None:
    db, _, _ = three_search_notebooks
    answers = Answers(db.registry)
    async with db.connection() as conn, transaction(conn):
        thread = await research.create(conn, CreateResearch(title="busy"))

    async def prepare():
        return await service.prepare(
            answers, ResearchSend(content=QUESTION), storage="test", thread_id=thread.id
        )

    async with aclosing(answers.events(await prepare())) as events:
        first = await anext(events)
        assert first.name == "message.started"
        from glm.store.chat import ThreadBusyError

        with pytest.raises(ThreadBusyError):
            await prepare()
        async with db.connection() as conn, transaction(conn):
            with pytest.raises(ThreadBusyError):
                await research.delete(conn, thread.id)
    async with db.connection() as conn, transaction(conn):
        assert (await research.messages(conn, thread.id, 20, None)).items[-1].status == "cancelled"
    async with aclosing(answers.events(await prepare())) as events:
        assert (await anext(events)).name == "message.started"
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update research_messages set generation_deadline=systimestamp-interval '1' minute "
                "where status='streaming'",
            )
        await asyncio.wait_for(answers.recover(), timeout=15)
        async with db.connection() as conn, transaction(conn):
            failed = (await research.messages(conn, thread.id, 20, None)).items[-1]
            assert (
                failed.status == "failed" and failed.error and failed.error["code"] == "interrupted"
            )
        tail = [e async for e in events]
        assert tail[-1].name == "error"
    assert (await service.answer(answers, await prepare())).status == "completed"


@pytest.mark.skipif(
    os.getenv("GLM_RESEARCH_BROWSER") != "1", reason="Needs built web/dist and local Chromium"
)
async def test_research_browser(
    three_search_notebooks: Corpus,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Production bundle and real sockets. Only the model/embeddings are deterministic."""

    db, models, _ = three_search_notebooks
    models.write_text(
        models.read_text().replace('model="deterministic"', 'model="deterministic"\ndelay=0.012')
    )
    web = Path(__file__).parents[2] / "web"
    assert await asyncio.to_thread((web / "dist/index.html").is_file)
    monkeypatch.setenv("GLM_WEB_DIST", str(web / "dist"))
    monkeypatch.setenv("GLM_SESSION_SECURE", "false")
    async with listening(create_app(registry=db.registry)) as port:
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            in {
                "PATH",
                "HOME",
                "TMPDIR",
                "PLAYWRIGHT_BROWSERS_PATH",
                "GLM_SHOTS_DIR",
                "GLM_RESEARCH_BROWSER",
            }
        }
        env.update(
            GLM_E2E_BASE_URL=f"http://127.0.0.1:{port}",
            GLM_LIVE_FIXTURES=str(tmp_path),
            GLM_RESEARCH_TEST_OWNER=OWNER["Authorization"].split()[1],
        )
        proc = await asyncio.create_subprocess_exec(
            "pnpm",
            "exec",
            "playwright",
            "test",
            "--config=playwright.live.config.ts",
            "research.spec.ts",
            cwd=web,
            env=env,
        )
        try:
            assert await asyncio.wait_for(proc.wait(), 120) == 0
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()


async def test_archive_keeps_copies_and_closes_writer(
    three_search_notebooks: Corpus, target: Sandbox, tmp_path: Path
) -> None:
    db, _, _ = three_search_notebooks
    answers = Answers(db.registry)
    async with db.connection() as conn, transaction(conn):
        thread = await research.create(
            conn, CreateResearch(title="archive", selection=Selection(notebooks=["second"]))
        )
    body = ResearchSend(content=QUESTION)
    result = await service.answer(
        answers, await service.prepare(answers, body, storage="test", thread_id=thread.id)
    )
    assert result.citations and result.citations[0].notebook == "second"
    path = tmp_path / "research.glma"
    async with aclosing(
        answers.events(await service.prepare(answers, body, storage="test", thread_id=thread.id))
    ) as events:
        assert (await anext(events)).name == "message.started"
        assert (
            await export_file(db.registry, "test", path, without_credentials=True, settings=FAST)
        )["verified"]
    restored = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert restored["verification"]["ok"]
    async with target.connection() as conn, transaction(conn):
        saved = (await research.messages(conn, thread.id, 20, None)).items
        assert saved[1].citations == result.citations
        assert (
            saved[-1].status == "failed"
            and saved[-1].error
            and saved[-1].error["code"] == "interrupted"
        )


async def test_retrieval_authority_planning_and_support(
    three_search_notebooks: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, ids = three_search_notebooks
    db.path.write_text(
        db.path.read_text().replace(
            "[databases.third]", '[databases.third]\nfederation="on_request"'
        )
    )
    answers = Answers(db.registry)
    calls = []
    original = FakeModel.stream

    async def observe(
        self: FakeModel, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        pools = [await db.registry.pool(s) for s in ("test", "second", "third")]
        calls.append((system, turns, [p.busy for p in pools]))
        async for event in original(self, system, turns, options):
            yield event

    monkeypatch.setattr(FakeModel, "stream", observe)
    async with db.connection() as conn, transaction(conn):
        thread = await research.create(conn, CreateResearch(title="plan"))
        token = await tokens.create(conn, TokenCreate(name="test"))
    sent = ResearchSend(content=QUESTION)
    result = await service.answer(
        answers, await service.prepare(answers, sent, storage="test", thread_id=thread.id)
    )
    assert [c[2] for c in calls] == [[0, 0, 0], [0, 0, 0]]
    assert calls[0][0].startswith("Plan a search")
    assert {p["notebook"] for p in json.loads(calls[-1][1][-1].content)["passages"]} == {
        "test",
        "second",
    }
    assert result.coverage and not result.coverage.partial
    assert [(s.notebook, s.status) for s in result.coverage.notebooks if s.status != "ok"] == [
        ("third", "skipped")
    ]
    prepared = await service.prepare(answers, sent, readable={"test": token.record.id})
    async with db.connection() as conn, transaction(conn):
        await tokens.revoke(conn, token.record.id)
    denied = await service.answer(answers, prepared)
    assert (
        denied.evidence == "none"
        and not denied.citations
        and denied.coverage
        and denied.coverage.partial
    )
    assert len(calls) == 3  # planner only, no writer when the grant disappeared
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, ids["test"], SourcePatch(enabled=False))
        await ingest.approve(conn, ids["test_derived"], 1, "user:owner")
    local = ResearchSend(content=QUESTION, selection=Selection(notebooks=["test"]))
    saved = await service.answer(
        answers, await service.prepare(answers, local, storage="test", thread_id=thread.id)
    )
    assert saved.support == "curated" and saved.evidence == "none"
    assert saved.citations[0].approved
    async with db.connection() as conn, transaction(conn):
        await ingest.unapprove(conn, ids["test_derived"], "user:owner")
        historical = (await research.messages(conn, thread.id, 50, None)).items[-1]
        assert historical.citations[0].approved and historical.support == "curated"
    fresh = await service.answer(
        answers, await service.prepare(answers, local, storage="test", thread_id=thread.id)
    )
    assert not fresh.citations and fresh.evidence == "none"
    before = len(calls)
    expired = await service.answer(answers, await service.prepare(answers, sent, deadline=0))
    assert expired.coverage and expired.coverage.partial
    assert {n.status for n in expired.coverage.notebooks} == {"timeout", "skipped"}
    assert not expired.citations and len(calls) == before


async def test_mcp_and_cli_use_same_scoped_answer(three_search_notebooks: Corpus) -> None:
    db, _, ids = three_search_notebooks
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="reader"))
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "--no-sync",
        "glm",
        "research",
        "ask",
        QUESTION,
        "-n",
        "second",
        "--store",
        "third",
        "--json",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), 45)
    assert proc.returncode == 0
    saved = json.loads(stdout)
    assert saved["thread_id"] and saved["citations"][0]["source_id"] == ids["second"]
    app = create_app(registry=db.registry)
    async with (
        listening(app) as port,
        httpx.AsyncClient(headers={"Authorization": f"Bearer {token.token}"}, timeout=30) as client,
        streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        assert "ask_notebooks" in {t.name for t in (await session.list_tools()).tools}
        res = await session.call_tool("ask_notebooks", {"question": QUESTION})
        assert not res.isError and res.structuredContent
        assert {c["source_id"] for c in res.structuredContent["citations"]} == {ids["test"]}
        assert ids["second"] not in str(res.content)
        assert "[test]" in str(res.content)
        refused = await session.call_tool("ask_notebooks", {"question": QUESTION, "history": []})
        assert refused.isError


async def test_disconnect_during_nonstream_writer(
    three_search_notebooks: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, _ = three_search_notebooks
    started = asyncio.Event()
    original = FakeModel.stream

    async def pause(
        self: FakeModel, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        if system.startswith("Plan a search"):
            async for event in original(self, system, turns, options):
                yield event
            return
        yield Delta("Solar battery [1] ")
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(FakeModel, "stream", pause)
    async with (
        listening(create_app(registry=db.registry)) as port,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=OWNER, timeout=20) as client,
    ):
        created = await client.post(ROOT, json={"title": "socket", "selection": SELECTION})
        path = ROOT + "/" + created.json()["id"] + "/messages"
        pending = asyncio.create_task(
            client.post(path, json={"content": QUESTION, "stream": False})
        )
        try:
            await asyncio.wait_for(started.wait(), 10)
            busy = await client.post(path, json={"content": QUESTION, "stream": False})
            assert busy.status_code == 409 and busy.json()["code"] == "thread_busy"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        async with asyncio.timeout(5):
            while True:
                last = (await client.get(path)).json()["items"][-1]
                if last["status"] != "streaming":
                    break
                await asyncio.sleep(0.05)
        assert last["status"] == "cancelled" and last["evidence"] is None
        assert last["citations"][0]["notebook"] in SELECTION["notebooks"]
