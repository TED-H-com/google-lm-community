import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from answer_data import PASSAGES, seed
from conftest import Sandbox
from pydantic import SecretStr

from glm.answer.service import Answers
from glm.answer.settings import AnswerSettings
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import transaction
from glm.dto import ChunkInput, NotebookPatch, SourceCreate, SourcePatch
from glm.embed import FakeEmbedder
from glm.llm.fake import FakeModel
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.retrieve import search
from glm.retrieve.text import oracle_query
from glm.retrieve.types import SearchRequest
from glm.store import blobs, chat, chunks, jobs, notebook, sources


@pytest.fixture
async def corpus(db: Sandbox):
    records = await seed(db.registry, db.slug, PASSAGES[:16])
    return records


@pytest.fixture
def profiles(tmp_path: Path) -> Profiles:
    path = tmp_path / "models.toml"
    path.write_text("""[profiles.fake]
provider="fake"
model="deterministic"
[profiles.slow]
provider="fake"
delay=0.05
[profiles.bad]
provider="fake"
behavior="invalid"
[profiles.uncited]
provider="fake"
behavior="uncited"
[profiles.error]
provider="fake"
behavior="error"
[defaults]
chat="fake"
fast="fake"
""")
    return Profiles(ModelSettings(models_file=path))


async def thread(db: Sandbox) -> str:
    async with db.connection() as conn, transaction(conn):
        return (await chat.create_thread(conn)).id


async def test_hostile_search_and_filters(db: Sandbox, corpus) -> None:
    hostile = [
        "AND NOT ABOUT",
        "& | - ~ % $ ? { } ( ) , ;",
        "繁體中文資料庫",
        "Oracle 資料庫 error ORA-02014",
        "中",
        "the and is to",
        "研究" * 1000,
        "😀𠮷",
        "a" * 2000,
        " ".join("a" * 60 + f"{n:03d}" for n in range(100)),
        "NEAR ACCUM MINUS SYN BT NT EQUIV WITHIN",
        "'});drop table sources;--",
    ]
    for query in hostile:
        for mode in ("hybrid", "text", "vector"):
            result = await search(db.registry, db.slug, SearchRequest(query=query, mode=mode))
            assert isinstance(result.hits, list)
    assert oracle_query("& 😀") is None
    assert len((oracle_query(hostile[-3]) or "").encode()) <= 3900
    result = await search(db.registry, db.slug, SearchRequest(query="ORA-02014", mode="text"))
    assert result.hits[0].source.title == "Oracle"
    assert result.hits[0].text_rank == 1
    ids = [corpus[0][0].id]
    many_ids = [*ids, *("0" * 22 + f"{n:04d}" for n in range(499))]
    many = await search(db.registry, db.slug, SearchRequest(query="太陽能", source_ids=many_ids))
    assert [h.source.id for h in many.hits] == ids
    result = await search(
        db.registry, db.slug, SearchRequest(query="太陽能", source_ids=ids, kinds=["note"])
    )
    assert {h.source.id for h in result.hits} == set(ids)
    assert not (
        await search(db.registry, db.slug, SearchRequest(query="太陽能", source_ids=[]))
    ).hits
    async with db.connection() as conn, transaction(conn):
        await sources.update(conn, ids[0], SourcePatch(enabled=False))
    assert not (
        await search(db.registry, db.slug, SearchRequest(query="太陽能", source_ids=ids))
    ).hits


async def test_neighbors_and_current_unicode(db: Sandbox) -> None:
    pieces = ["第一段😀𠮷。", "第二段是目標 identifierZX。", "最後一段。"]
    text = "\n".join(pieces)
    vectors = await FakeEmbedder().embed_documents(pieces)
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note"))
        offset = 0
        inputs = []
        for piece in pieces:
            inputs.append(
                ChunkInput(text_content=piece, char_start=offset, char_end=offset + len(piece))
            )
            offset += len(piece) + 1
        await sources.add_version(conn, source.id, text, inputs, embeddings=vectors)
    result = await search(
        db.registry, db.slug, SearchRequest(query="identifierZX", mode="text", expand_neighbors=1)
    )
    assert result.hits[0].passage_text == text
    assert result.hits[0].chunk.text == pieces[1]
    assert result.hits[0].chunk.char_start == len(pieces[0]) + 1
    async with db.connection() as conn, transaction(conn):
        await sources.add_version(
            conn,
            source.id,
            "replacement",
            [ChunkInput(text_content="replacement", char_start=0, char_end=11)],
            embeddings=await FakeEmbedder().embed_documents(["replacement"]),
        )
    assert not (
        await search(db.registry, db.slug, SearchRequest(query="identifierZX", mode="text"))
    ).hits


@pytest.mark.parametrize("mode", ["full", "retrieval", "auto"])
async def test_context_and_citation_snapshot(db: Sandbox, corpus, profiles: Profiles, mode) -> None:
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    prepared = await answers.prepare(
        db.slug, tid, MessageRequest(content="Unicode 😀𠮷 碼位", context_mode=mode)
    )
    result = await answers.answer(prepared)
    message = result.assistant_message
    assert message.status == "completed"
    assert message.citations and message.model and message.usage
    assert "<glm-meta>" not in message.content
    async with db.connection() as conn:
        trace = await chat.get_trace(conn, message.id)
        assert trace["mode"] == ("full" if mode == "auto" else mode)
        for citation in message.citations:
            chunk = await chunks.get(conn, citation.chunk_id)
            assert (
                chunk
                and chunk.char_start <= citation.char_start < citation.char_end <= chunk.char_end
            )
            assert (
                await chunks.read_range(
                    conn,
                    citation.source_id,
                    citation.version,
                    citation.char_start,
                    citation.char_end,
                )
                == citation.quote
            )
    async with db.connection() as conn, transaction(conn):
        for citation in message.citations:
            await sources.hard_delete(conn, citation.source_id)
    async with db.connection() as conn:
        snapshot = await chat.get_message(conn, message.id)
        assert all(not c.available for c in snapshot.citations)
        assert [c.quote for c in snapshot.citations] == [c.quote for c in message.citations]


async def test_followup_evidence_and_overrides(db: Sandbox, corpus, profiles: Profiles) -> None:
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    first = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板如何發電？"))
    )
    assert first.assistant_message.citations
    follow = await answers.answer(
        await answers.prepare(
            db.slug, tid, MessageRequest(content="那它的缺點呢？", context_mode="retrieval")
        )
    )
    async with db.connection() as conn:
        trace = await chat.get_trace(conn, follow.assistant_message.id)
    assert "太陽能板" in trace["query_as_rewritten"]
    assert trace["hits"]
    unrelated = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="恐龍的名字是什麼？"))
    )
    assert unrelated.assistant_message.evidence == "none" and unrelated.assistant_message.gap
    async with db.connection() as conn, transaction(conn):
        await notebook.update(
            conn, NotebookPatch(settings={"models": {"chat": "bad", "fast": "fake"}})
        )
    invalid = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板"))
    )
    assert "[999]" in invalid.assistant_message.content
    assert any(
        w.code == "invalid_citation" and w.marker == 999
        for w in invalid.assistant_message.warning_details
    )
    assert invalid.assistant_message.evidence != "grounded"
    assert invalid.assistant_message.warnings
    override = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板", model="uncited"))
    )
    assert (
        override.assistant_message.evidence == "none" and not override.assistant_message.citations
    )


async def seed_derived_note(db: Sandbox) -> None:
    text = "衍生內容：太陽能板將日光轉換為電力。"
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="note", provenance="derived", title="Summary")
        )
        await sources.add_version(
            conn,
            source.id,
            text,
            [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
            embeddings=await FakeEmbedder().embed_documents([text]),
        )


async def test_cli_closed_pipe_cancels_before_exit(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_cli import invoke

    await seed(db.registry, db.slug, PASSAGES[:1])
    tid = await thread(db)
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles.settings.models_file))
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as reader:
        with os.fdopen(write_fd, "wb") as writer:
            process = await asyncio.create_subprocess_exec(
                str(Path(sys.executable).with_name("glm")),
                "ask",
                db.slug,
                "太陽能板發電測試資料",
                "--thread",
                tid,
                "--model",
                "slow",
                env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
                stdout=writer,
                stderr=asyncio.subprocess.PIPE,
            )
        first = await asyncio.to_thread(reader.read, 12)
    _, stderr = await process.communicate()
    async with db.connection() as conn:
        _, assistant = (await chat.list_messages(conn, tid)).items
    assert first
    assert (assistant.status, process.returncode, stderr) == ("cancelled", 141, b"")
    followup = await invoke(db, "ask", db.slug, "太陽能板", "--thread", tid)
    assert f"Thread: {tid}" in followup


async def test_cli_prints_validated_notice_before_citations(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from test_cli import invoke

    await seed_derived_note(db)
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles.settings.models_file))
    out = tmp_path / "answer.md"
    text = await invoke(db, "ask", db.slug, "太陽能板", "--out", str(out))
    notice = "這個回答只有衍生內容支持，尚無原始來源佐證。"
    answer, citations = text.split("\n\n[1] Summary ", 1)
    assert answer.endswith(notice)
    assert text.count(notice) == 1
    assert answer == out.read_text()
    assert citations.startswith("(v1, ") and "\nThread: " in citations


@pytest.mark.parametrize(
    "requested,mode,expected",
    [("page", "correct", "page"), ("auto", "bad", "markdown")],
)
async def test_cli_prints_only_validated_page_after_reset(
    db: Sandbox,
    profiles: Profiles,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    requested: str,
    mode: str,
    expected: str,
) -> None:
    from test_pages import ScriptedPages
    from typer.testing import CliRunner

    from glm.cli.main import app

    await seed(db.registry, db.slug, [("Trees", "Before 🌿𠮷. Trees 🌿𠮷 reduce heat.")])
    tid = await thread(db)
    model = ScriptedPages(mode)
    monkeypatch.setattr(Profiles, "build", lambda self, profile: model)
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles.settings.models_file))
    out = tmp_path / "answer"
    args = ["ask", db.slug, "Trees heat", "--thread", tid, "--format", requested, "--out", str(out)]
    result = await asyncio.to_thread(CliRunner().invoke, app, args)

    assert result.exit_code == 0, result.stderr
    async with db.connection() as conn:
        _, stored = (await chat.list_messages(conn, tid)).items
    assert model.rounds > 1
    assert stored.status == "completed" and stored.format == expected
    assert result.stdout.split("\n\n[1] Trees ", 1)[0] == stored.content
    assert "diverged" not in caplog.text
    if expected == "page":
        assert "[[P1]]" in stored.content and "<!doctype html" in out.read_text().lower()
    else:
        assert "[1]" in stored.content and "[[P1]]" not in stored.content
        assert out.read_text() == stored.content


@pytest.mark.parametrize("model", ["fake", "error"])
async def test_cli_failed_page_prints_stored_partial_only(
    db: Sandbox,
    profiles: Profiles,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    model: str,
) -> None:
    from typer.testing import CliRunner

    from glm.cli.main import app

    await seed_derived_note(db)
    tid = await thread(db)
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_MODELS_FILE", str(profiles.settings.models_file))
    out = tmp_path / "page.md"
    args = ["ask", db.slug, "太陽能板", "--thread", tid, "--format", "page", "--model", model]
    result = await asyncio.to_thread(CliRunner().invoke, app, [*args, "--out", str(out)])

    async with db.connection() as conn:
        _, stored = (await chat.list_messages(conn, tid)).items
    assert stored.status == "failed" and stored.error
    # The standard fake fails on the correction prompt after reset. The error
    # profile fails mid-draft and leaves a nonempty partial answer.
    assert bool(stored.content) == (model == "error")
    assert result.exit_code == 1 and stored.error["detail"] in result.stderr
    assert result.stdout == f"{stored.content}\n\nThread: {tid}; evidence: {stored.evidence}\n"
    assert "diverged" not in caplog.text
    assert not out.exists()


async def test_derived_context_and_note(db: Sandbox, profiles: Profiles) -> None:
    await seed_derived_note(db)
    assert not (
        await search(db.registry, db.slug, SearchRequest(query="太陽能", include_derived=False))
    ).hits
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    result = await answers.answer(
        await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板"))
    )
    assert result.assistant_message.evidence == "none"
    assert "衍生" in result.assistant_message.content
    saved = await answers.save_note(db.slug, result.assistant_message.id, "user:test")
    async with db.connection() as conn:
        note = await sources.get(conn, saved.source_id)
        job = await jobs.get(conn, saved.job_id)
        assert note and note.provenance == "derived" and note.status == "pending"
        assert job and job.kind == "source.ingest" and job.payload["reason"] == "create"
        assert job.dedupe_key == f"source.ingest:{note.id}:{job.payload['raw_sha256']}"
        raw = await blobs.get(conn, job.payload["raw_sha256"])
        assert raw and b"[1]" in raw and "衍生" in raw.decode()


async def test_answer_planning_preserves_configuration_error(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare_exchange(
        db.slug, None, MessageRequest(content="太陽能板如何運作？")
    )
    assert db.config.password_env is not None
    monkeypatch.delenv(db.config.password_env)
    with pytest.raises(MissingNotebookConfiguration):
        await answers.plan(prepared, [])


@pytest.mark.parametrize("stored", [False, True])
async def test_answer_stream_preserves_configuration_error(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    answers = Answers(db.registry, profiles)
    thread_id = await thread(db) if stored else None
    prepared = await answers.prepare_exchange(
        db.slug, thread_id, MessageRequest(content="太陽能板如何運作？")
    )
    stream = answers.events(prepared)
    assert (await anext(stream)).name == "message.started"
    assert db.config.password_env is not None
    password = os.environ[db.config.password_env]
    monkeypatch.delenv(db.config.password_env)
    try:
        events = [event async for event in stream]
    finally:
        monkeypatch.setenv(db.config.password_env, password)
    assert events[-1].name == "error"
    assert events[-1].data["status"] == 503
    assert events[-1].data["code"] == "notebook_configuration_unavailable"
    assert events[-1].data["message"]["error"]["code"] == "notebook_configuration_unavailable"
    assert db.config.password_env not in json.dumps(events[-1].data)


@pytest.mark.parametrize(
    "route", ["native", "native_nonstream", "native_ask", "openai_stream", "openai_nonstream"]
)
async def test_answer_routes_preserve_midstream_configuration_error(
    db: Sandbox, profiles: Profiles, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    db.registry.settings.owner_token = SecretStr("owner")
    answers = Answers(db.registry, profiles)
    app = create_app(registry=db.registry)
    app.state.answers = answers
    thread_id = await thread(db) if route.startswith("native") else None
    assert db.config.password_env is not None
    password_env = db.config.password_env
    password = os.environ[password_env]
    context = answers.context

    async def unavailable_context(*args, **kwargs):
        monkeypatch.delenv(password_env, raising=False)
        return await context(*args, **kwargs)

    monkeypatch.setattr(answers, "context", unavailable_context)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer owner"},
    ) as client:
        try:
            if route == "native_ask":
                response = await client.post(
                    "/api/v1/notebooks/test/ask",
                    json={"question": "太陽能板如何運作？", "thread_id": thread_id},
                )
            elif route.startswith("native"):
                response = await client.post(
                    f"/api/v1/notebooks/test/threads/{thread_id}/messages",
                    json={"content": "太陽能板如何運作？", "stream": route == "native"},
                )
            else:
                response = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "test",
                        "messages": [{"role": "user", "content": "太陽能板如何運作？"}],
                        "stream": route == "openai_stream",
                    },
                )
        finally:
            monkeypatch.setenv(password_env, password)
    assert response.status_code == (
        503 if route in {"native_nonstream", "native_ask", "openai_nonstream"} else 200
    )
    assert "notebook_configuration_unavailable" in response.text
    assert password_env not in response.text


async def test_stream_failure_cancel_and_no_connection(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    events = [
        event
        async for event in answers.events(
            await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板", model="error"))
        )
    ]
    assert [e.name for e in events if e.name != "progress"][:2] == ["message.started", "retrieval"]
    assert events[-1].name == "error"
    assert events[-1].data["message"]["status"] == "failed"
    assert events[-1].data["message"]["content"]
    slow = FakeModel(delay=0.02)
    monkeypatch.setattr(profiles, "build", lambda profile: slow)
    stream = answers.events(
        await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    )
    started = await anext(stream)
    assistant_id = started.data["assistant_message"]["id"]
    while (await anext(stream)).name != "retrieval":
        pass
    while (await anext(stream)).name != "delta":
        pass
    assert (await db.registry.pool(db.slug)).busy == 0
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.005)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await stream.aclose()
    assert slow.cancelled
    async with db.connection() as conn:
        cancelled = await chat.get_message(conn, assistant_id)
    assert cancelled.status == "cancelled" and cancelled.content


async def test_api_contracts_auth_pagination(db: Sandbox, corpus, profiles: Profiles) -> None:
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    prefix = "/api/v1/notebooks/test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(prefix + "/threads")).status_code == 401
        client.headers["Authorization"] = "Bearer owner"
        assert (await client.get("/api/v1/models")).json()["defaults"]["chat"] == "fake"
        found = await client.post(prefix + "/search", json={"query": "ORA-02014", "mode": "text"})
        assert found.status_code == 200, found.text
        assert "text" in found.json()["hits"][0]["chunk"]
        assert "text_content" not in found.json()["hits"][0]["chunk"]
        created = await client.post(prefix + "/threads", json={})
        assert created.status_code == 201
        tid = created.json()["id"]
        result = await client.post(
            prefix + f"/threads/{tid}/messages", json={"content": "太陽能板", "stream": False}
        )
        assert result.status_code == 200, result.text
        msg = result.json()["assistant_message"]
        assert set(msg) == {
            "id",
            "thread_id",
            "role",
            "content",
            "format",
            "provenance",
            "status",
            "citations",
            "markers",
            "evidence",
            "support",
            "gap",
            "gap_code",
            "suggestions",
            "model",
            "usage",
            "warnings",
            "error",
            "created_at",
        }
        assert msg["provenance"] == "derived"
        # The fake model names no gap of its own, so the server supplied the sentence and says so.
        assert msg["gap_code"] == "insufficient_evidence"
        for i in range(2):
            await client.post(prefix + "/threads", json={"title": f"thread {i}"})
        first = (await client.get(prefix + "/threads?limit=2")).json()
        second = (
            await client.get(
                prefix + "/threads", params={"limit": 2, "cursor": first["next_cursor"]}
            )
        ).json()
        assert len(first["items"]) + len(second["items"]) == 3
        page = (await client.get(prefix + f"/threads/{tid}/messages?limit=1")).json()
        assert page["items"][0]["role"] == "user" and page["next_cursor"]
        assert (await client.patch(prefix + f"/threads/{tid}", json={"title": "New title"})).json()[
            "title"
        ] == "New title"
        assert (await client.get(prefix + f"/threads/{tid}")).json()["message_count"] == 2
        streamed = await client.post(
            prefix + f"/threads/{tid}/messages", json={"content": "太陽能板"}
        )
        assert streamed.status_code == 200
        names = [line[7:] for line in streamed.text.splitlines() if line.startswith("event: ")]
        names = [name for name in names if name != "progress"]
        assert names[:2] == ["message.started", "retrieval"] and names[-1] == "message.completed"
        assert "<glm-meta>" not in streamed.text
        assert (await client.post(prefix + f"/messages/{msg['id']}/note")).status_code == 202
        one_shot = await client.post(prefix + "/ask", json={"question": "太陽能板"})
        assert one_shot.status_code == 200, one_shot.text
        assert set(one_shot.json()) == {"thread_id", "message"}
        for url in ("/threads/missing", "/threads/missing/messages"):
            error = await client.get(prefix + url)
            assert (
                error.status_code == 404
                and error.headers["content-type"] == "application/problem+json"
            )
        assert (await client.delete(prefix + f"/threads/{tid}")).status_code == 204
        assert (await client.get(prefix + f"/threads/{tid}")).status_code == 404


async def test_disconnect_via_sse_helper(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    from starlette.requests import Request

    from glm.api.sse import stream as sse_stream

    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    slow = FakeModel(delay=0.05)
    monkeypatch.setattr(profiles, "build", lambda profile: slow)
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    response = sse_stream(
        Request({"type": "http"}, receive=receive), answers.events(prepared), 0.01
    )
    frames = aiter(response.body_iterator)
    assistant_id = None
    while True:
        frame = str(await anext(frames))
        if "event: message.started" in frame:
            data = json.loads(frame.split("data: ")[1])
            assistant_id = data["assistant_message"]["id"]
        if "event: delta" in frame:
            break
    # Start the next provider read, then observe a heartbeat while it is pending.
    while "heartbeat" not in str(await anext(frames)):
        pass
    disconnect.set()
    async for _ in frames:
        pass
    assert slow.cancelled and assistant_id
    async with db.connection() as conn:
        assert (await chat.get_message(conn, assistant_id)).status == "cancelled"
    assert (await db.registry.pool(db.slug)).busy == 0


async def test_context_budget_and_source_order(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    settings = AnswerSettings(answer_full_threshold=128, answer_context_tokens=128)
    answers = Answers(db.registry, profiles, settings)
    prepared = await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    mode, passages, _ = await answers.context(prepared, "太陽能板")
    assert mode == "retrieval"
    from glm.answer.prompt import payload
    from glm.embed import estimate_tokens

    assert sum(estimate_tokens(payload("", [p])) for p in passages) <= 128
    async with db.connection() as conn, transaction(conn):
        await notebook.update(
            conn, NotebookPatch(settings={"answers": {"full_threshold_tokens": 40000}})
        )
    prepared = await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    assert (await answers.context(prepared, "太陽能板"))[0] == "full"
    settings.answer_full_max_tokens = 128
    with pytest.raises(Exception, match="context limit"):
        await answers.context(prepared, "太陽能板")


async def test_citation_narrowing_and_grounded_units(db: Sandbox, profiles: Profiles) -> None:
    from glm.answer.citations import narrow, validate
    from glm.answer.types import Message
    from glm.dto import new_id, now

    text = "無關的開頭😀𠮷。太陽能板使用日光發電。陰天發電量下降。"
    records = await seed(db.registry, db.slug, [("Citation test", text)])
    result = await search(db.registry, db.slug, SearchRequest(query="太陽能板", mode="text"))
    assert len(result.hits) == 1
    message = Message(
        id=new_id(),
        thread_id=await thread(db),
        role="assistant",
        status="completed",
        content="太陽能板使用日光發電。[1]",
        created_at=now(),
    )
    validate(message, result.hits, {"evidence": "grounded"}, True)
    assert message.evidence == "grounded"
    assert message.citations[0].quote == "太陽能板使用日光發電。"
    assert message.citations[0].char_start == len("無關的開頭😀𠮷。")
    async with db.connection() as conn:
        c = message.citations[0]
        assert (
            await chunks.read_range(conn, records[0][0].id, 1, c.char_start, c.char_end) == c.quote
        )
    message.citations.clear()
    message.content = "太陽能板使用日光發電。[1] 無來源支持的新資訊。"
    validate(message, result.hits, {"evidence": "grounded"}, True)
    assert message.evidence == "partial" and message.gap
    coffee = (
        "Cold brew coffee steeps in cool water for twelve hours. "
        "Long extraction gives smooth flavor."
    )
    assert narrow(
        coffee, "Cold brew coffee gets smooth flavor from long extraction in cool water."
    ) == (0, len(coffee))


async def test_concurrent_generation_limit(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    answers = Answers(db.registry, profiles, AnswerSettings(answer_concurrency=1))
    slow = FakeModel(delay=0.01)
    monkeypatch.setattr(profiles, "build", lambda profile: slow)
    first = answers.events(
        await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    )
    second = answers.events(
        await answers.prepare(db.slug, await thread(db), MessageRequest(content="太陽能板"))
    )
    assert (await anext(first)).name == "message.started"
    waiting = asyncio.create_task(anext(second))
    await asyncio.sleep(0.03)
    assert not waiting.done()
    await first.aclose()
    assert (await asyncio.wait_for(waiting, 2)).name == "message.started"
    await second.aclose()


async def test_busy_thread_and_readonly_token(db: Sandbox, corpus, profiles: Profiles) -> None:
    from glm.dto import TokenCreate
    from glm.store import tokens

    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    events = answers.events(await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板")))
    await anext(events)
    try:
        with pytest.raises(chat.ThreadBusyError):
            await answers.prepare(db.slug, tid, MessageRequest(content="second"))
        db.registry.settings.owner_token = SecretStr("owner")
        app = create_app(registry=db.registry)
        app.state.answers = answers
        async with db.connection() as conn, transaction(conn):
            token = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.headers["Authorization"] = "Bearer owner"
            response = await client.post(
                f"/api/v1/notebooks/test/threads/{tid}/messages", json={"content": "second"}
            )
            assert response.status_code == 409 and response.json()["code"] == "thread_busy"
            client.headers["Authorization"] = f"Bearer {token.token}"
            assert (await client.get("/api/v1/notebooks/test/threads")).status_code == 200
            response = await client.post(
                "/api/v1/notebooks/test/ask", json={"question": "forbidden"}
            )
            assert response.status_code == 403
    finally:
        await events.aclose()


async def test_notebook_model_list_for_token_sessions(db: Sandbox, tmp_path: Path) -> None:
    """A reader of a notebook sees what to ask with; why a profile is down is the owner's."""
    from glm.dto import TokenCreate
    from glm.store import tokens

    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[profiles.remote]\nprovider="anthropic"\nmodel="claude-opus-5-5"\n'
        'api_key_env="GLM_TEST_KEY_THAT_IS_NOT_SET"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    db.registry.settings.owner_token = SecretStr("owner")
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=path)))
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    reader = {"Authorization": f"Bearer {token.token}"}
    owner = {"Authorization": "Bearer owner"}
    route = "/api/v1/notebooks/test/models"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(route)).status_code == 401
        assert (
            await client.get(route, headers={"Authorization": "Bearer nope"})
        ).status_code == 401
        assert (await client.get("/api/v1/models", headers=reader)).status_code == 401
        seen = await client.get(route, headers=reader)
        assert seen.status_code == 200, seen.text
        items = {item["name"]: item for item in seen.json()["items"]}
        assert items["fake"]["available"] is True and items["remote"]["available"] is False
        assert all(item["reason"] is None for item in items.values())
        assert "GLM_TEST_KEY_THAT_IS_NOT_SET" not in seen.text
        assert seen.json()["defaults"] == {"chat": "fake", "fast": "fake"}
        for path_ in (route, "/api/v1/models"):
            full = await client.get(path_, headers=owner)
            assert full.status_code == 200, full.text
            reasons = {item["name"]: item["reason"] for item in full.json()["items"]}
            assert "GLM_TEST_KEY_THAT_IS_NOT_SET" in (reasons["remote"] or "")


async def test_assistant_messages_always_have_derived_provenance(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    from glm.answer.types import Message, ModelRef
    from glm.db.sql import execute, one
    from glm.dto import new_id, now
    from glm.openai_compat import service as openai_service
    from glm.openai_compat.models import CompletionRequest

    answers = Answers(db.registry, profiles)

    # Unstored exchanges: complete and partial failed.
    unstored_ok = [
        e
        async for e in answers.events(
            await answers.prepare_exchange(db.slug, None, MessageRequest(content="太陽能板"))
        )
    ]
    started_ok = next(e for e in unstored_ok if e.name == "message.started")
    completed_ok = next(e for e in unstored_ok if e.name == "message.completed")
    assert started_ok.data["assistant_message"].get("provenance") == "derived"
    assert "provenance" not in started_ok.data["user_message"]
    assert completed_ok.data["message"].get("provenance") == "derived"

    unstored_err = [
        e
        async for e in answers.events(
            await answers.prepare_exchange(
                db.slug, None, MessageRequest(content="太陽能板", model="error")
            )
        )
    ]
    started_err = next(e for e in unstored_err if e.name == "message.started")
    failed_err = next(e for e in unstored_err if e.name == "error")
    assert started_err.data["assistant_message"]["provenance"] == "derived"
    assert failed_err.data["message"]["status"] == "failed"
    assert failed_err.data["message"]["content"]
    assert failed_err.data["message"]["provenance"] == "derived"

    # Stored exchanges over the HTTP API: completed, partial failed, cancelled, and recovered.
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    app.state.answers = answers
    prefix = "/api/v1/notebooks/test"
    headers = {"Authorization": "Bearer owner"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        tid = (await client.post(prefix + "/threads", json={}, headers=headers)).json()["id"]

        non_stream = await client.post(
            prefix + f"/threads/{tid}/messages",
            json={"content": "太陽能板", "stream": False},
            headers=headers,
        )
        assert non_stream.status_code == 200, non_stream.text
        assert "provenance" not in non_stream.json()["user_message"]
        assert non_stream.json()["assistant_message"]["provenance"] == "derived"

        one_shot = await client.post(
            prefix + "/ask", json={"question": "太陽能板"}, headers=headers
        )
        assert one_shot.status_code == 200, one_shot.text
        assert one_shot.json()["message"]["provenance"] == "derived"

        stream_err = await client.post(
            prefix + f"/threads/{tid}/messages",
            json={"content": "太陽能板", "model": "error"},
            headers=headers,
        )
        assert stream_err.status_code == 200
        err_events = [
            json.loads(line[6:])
            for line in stream_err.text.splitlines()
            if line.startswith("data: ")
        ]
        assert err_events[0]["assistant_message"]["provenance"] == "derived"
        assert err_events[-1]["message"]["status"] == "failed"
        assert err_events[-1]["message"]["content"]
        assert err_events[-1]["message"]["provenance"] == "derived"

        # Interrupted streaming row recovered by age recovery retains derived provenance.
        async with db.connection() as conn, transaction(conn):
            orphan_tid = (await chat.create_thread(conn)).id
            _, orphan_assistant = await chat.start_exchange(
                conn,
                orphan_tid,
                "question",
                ModelRef(profile="fake", provider="fake", model="deterministic"),
                generation_seconds=10,
            )
            row = await one(
                conn, "select metadata from messages where id=:id", {"id": orphan_assistant.id}
            )
            assert row and row["metadata"]["provenance"] == "derived"
            await execute(
                conn,
                "update messages set created_at=systimestamp-numtodsinterval(60,'SECOND'), "
                "content='partial before crash' where id=:id",
                {"id": orphan_assistant.id},
            )
        recovered = (
            await client.get(prefix + f"/threads/{orphan_tid}/messages", headers=headers)
        ).json()["items"]
        assert recovered[-1]["status"] == "failed"
        assert recovered[-1]["content"] == "partial before crash"
        assert recovered[-1]["provenance"] == "derived"

        # Cancelled partial stored answer keeps derived provenance.
        slow = FakeModel(delay=0.02)
        monkeypatch.setattr(profiles, "build", lambda _: slow)
        cancel_tid = await thread(db)
        stream = answers.events(
            await answers.prepare(db.slug, cancel_tid, MessageRequest(content="太陽能板"))
        )
        while (await anext(stream)).name != "delta":
            pass
        await stream.aclose()
        cancelled_items = (
            await client.get(prefix + f"/threads/{cancel_tid}/messages", headers=headers)
        ).json()["items"]
        assert cancelled_items[-1]["status"] == "cancelled"
        assert cancelled_items[-1]["content"]
        assert cancelled_items[-1]["provenance"] == "derived"

        listed = (await client.get(prefix + f"/threads/{tid}/messages", headers=headers)).json()[
            "items"
        ]
        assert [m["provenance"] for m in listed if m["role"] == "assistant"] == [
            "derived",
            "derived",
        ]
        assert all("provenance" not in m for m in listed if m["role"] == "user")

    # Sibling: OpenAI-compat fast utility assistant message.
    monkeypatch.setattr(profiles, "build", lambda _: FakeModel())
    utility_msg = await openai_service.fast(
        answers,
        db.slug,
        CompletionRequest.model_validate(
            {
                "model": "test",
                "messages": [{"role": "user", "content": "Generate tags for this conversation"}],
            }
        ),
    )
    assert utility_msg.provenance == "derived"
    assert utility_msg.model_dump(mode="json")["provenance"] == "derived"

    # Direct Message creation: assistant gets derived provenance, user stays unlabelled.
    direct_user = Message(
        id=new_id(), thread_id="", role="user", content="hi", status="completed", created_at=now()
    )
    direct_assistant = Message(
        id=new_id(), thread_id="", role="assistant", status="streaming", created_at=now()
    )
    assert direct_user.provenance is None
    assert "provenance" not in direct_user.model_dump(mode="json")
    assert direct_assistant.provenance == "derived"
    assert direct_assistant.model_dump(mode="json")["provenance"] == "derived"


def _marker_spans(message: dict) -> list[dict[str, int]]:
    from glm.answer.citations import find_markers

    valid = {item["marker"] for item in message["citations"]}
    return [
        {"marker": span.marker, "start": span.start, "end": span.end}
        for span in find_markers(message["content"], valid=valid)
    ]


def _sse(text: str) -> dict[str, dict]:
    found: dict[str, dict] = {}
    name = None
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: ") and name:
            found[name] = json.loads(line[6:])
            name = None
    return found


async def test_c3d_serialized_messages_carry_code_point_markers(
    db: Sandbox, profiles: Profiles, monkeypatch
) -> None:
    """API messages carry find_markers spans in code points, and storage does not."""
    from glm.answer.types import Message
    from glm.db.sql import one
    from glm.llm.base import Delta, Final
    from glm.openai_compat.service import public_message

    passage = "Trees cool city streets by blocking solar radiation."
    body = "Trees 😀[1] stay.\n\n[1]: https://example.com\n\nAlso [1]."
    meta = '{"evidence":"grounded","quotes":[{"marker":1,"quote":"Trees cool city streets"}]}'
    await seed(db.registry, db.slug, [("Shade", passage)])

    class Scripted(FakeModel):
        async def stream(self, system, turns, options):
            yield Delta(body)
            yield Delta(f"<glm-meta>{meta}</glm-meta>")
            yield Final(body, "end_turn")

    def build(profile):
        if profile.behavior == "error":
            return FakeModel("error")
        return Scripted()

    monkeypatch.setattr(profiles, "build", build)
    db.registry.settings.owner_token = SecretStr("owner")
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, profiles)
    prefix = "/api/v1/notebooks/test"
    headers = {"Authorization": "Bearer owner"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        tid = (await client.post(prefix + "/threads", json={}, headers=headers)).json()["id"]
        sent = await client.post(
            prefix + f"/threads/{tid}/messages",
            json={"content": "city streets [1]", "stream": False},
            headers=headers,
        )
        assert sent.status_code == 200, sent.text
        user = sent.json()["user_message"]
        assistant = sent.json()["assistant_message"]
        assert "[1]" in user["content"]
        assert user["markers"] == []
        content = assistant["content"]
        emoji = content.index("😀")
        assert content[emoji + 1 : emoji + 4] == "[1]"
        assert assistant["markers"] == _marker_spans(assistant)
        assert assistant["markers"][0] == {"marker": 1, "start": emoji + 1, "end": emoji + 4}
        assert [item["marker"] for item in assistant["markers"]] == [1, 1]
        definition = content.index("[1]: https://example.com")
        assert all(item["start"] != definition for item in assistant["markers"])
        projected = public_message(Message.model_validate(assistant), "test")
        assert "markers" not in projected
        assert set(projected) == {
            "role",
            "content",
            "glm_citations",
            "glm_evidence",
            "glm_support",
            "glm_gap",
            "glm_provenance",
        }

        listed = (await client.get(prefix + f"/threads/{tid}/messages", headers=headers)).json()
        assert [item["markers"] for item in listed["items"]] == [
            user["markers"],
            assistant["markers"],
        ]

        asked = await client.post(
            prefix + "/ask", json={"question": "city streets [1]"}, headers=headers
        )
        assert asked.status_code == 200, asked.text
        asked_message = asked.json()["message"]
        assert asked_message["markers"] == _marker_spans(asked_message)
        assert asked_message["markers"][0]["start"] == asked_message["content"].index("😀") + 1

        streamed = await client.post(
            prefix + f"/threads/{tid}/messages",
            json={"content": "city streets [1]"},
            headers=headers,
        )
        assert streamed.status_code == 200, streamed.text
        events = _sse(streamed.text)
        assert events["message.started"]["user_message"]["markers"] == []
        assert events["message.started"]["assistant_message"]["markers"] == []
        completed = events["message.completed"]["message"]
        assert completed["markers"] == _marker_spans(completed)
        assert completed["markers"][0]["start"] == completed["content"].index("😀") + 1

        failed = await client.post(
            prefix + f"/threads/{tid}/messages",
            json={"content": "city streets [1]", "model": "error"},
            headers=headers,
        )
        assert failed.status_code == 200, failed.text
        error = _sse(failed.text)["error"]["message"]
        assert error["markers"] == _marker_spans(error)

        async with db.connection() as conn, transaction(conn):
            row = await one(
                conn, "select metadata from messages where id=:id", {"id": assistant["id"]}
            )
        assert row is not None and "markers" not in row["metadata"]


async def test_c3e_uncited_message_serialization_skips_find_markers(
    db: Sandbox, monkeypatch
) -> None:
    """A message without citations serializes markers: [] without calling find_markers."""
    from glm.answer import citations as answer_citations
    from glm.answer.types import ModelRef

    tid = await thread(db)
    async with db.connection() as conn, transaction(conn):
        _, assistant = await chat.start_exchange(
            conn, tid, "Question [1]", ModelRef(profile="p", provider="fake", model="m")
        )
        assistant.content = "Uncited answer with [1]."
        assistant.status = "completed"
        await chat.finish(conn, assistant, {})
        listed = await chat.list_messages(conn, tid, limit=10)

    calls: list[str] = []
    original = answer_citations.find_markers

    def tracked(text: str, **kwargs):
        calls.append(text)
        return original(text, **kwargs)

    monkeypatch.setattr(answer_citations, "find_markers", tracked)
    dumped = [item.model_dump(mode="json") for item in listed.items]
    assert [item["content"] for item in dumped] == ["Question [1]", "Uncited answer with [1]."]
    assert [item["markers"] for item in dumped] == [[], []]
    assert calls == []


async def test_open_locks_and_checks_idle_before_reading_history(
    db: Sandbox, corpus, profiles: Profiles, monkeypatch
) -> None:
    from glm.llm.base import Delta, Final

    opening_calls = 0

    class TrackingOpeningHook:
        async def opening(self, conn, prepared):
            nonlocal opening_calls
            opening_calls += 1

        async def closing(self, conn, prepared, message):
            pass

    answers = Answers(db.registry, profiles)
    tid = await thread(db)
    prepared1 = await answers.prepare(db.slug, tid, MessageRequest(content="太陽能板如何發電？"))
    prepared2 = await answers.prepare_exchange(
        db.slug, tid, MessageRequest(content="那它的缺點呢？"), hooks=TrackingOpeningHook()
    )

    streaming = asyncio.Event()
    allow_finish = asyncio.Event()

    class GatedFirst(FakeModel):
        async def stream(self, system, turns, options):
            if system.startswith("Title"):
                yield Delta("Title")
                yield Final("Title", "end_turn")
                return
            yield Delta("太陽能板使用日光發電。[1]")
            streaming.set()
            await allow_finish.wait()
            yield Final("太陽能板使用日光發電。[1]", "end_turn")

    monkeypatch.setattr(profiles, "build", lambda _: GatedFirst())
    task1 = asyncio.create_task(answers.answer(prepared1))
    try:
        await asyncio.wait_for(streaming.wait(), 5)
        history_calls = 0
        original_history = chat.history

        async def racing_history(conn, thread_id):
            nonlocal history_calls
            history_calls += 1
            items = await original_history(conn, thread_id)
            if history_calls == 1:
                allow_finish.set()
                await asyncio.wait_for(task1, 5)
            return items

        monkeypatch.setattr(chat, "history", racing_history)
        with pytest.raises(chat.ThreadBusyError):
            await answers._open(prepared2)
        assert opening_calls == 0
        assert history_calls == 0
    finally:
        allow_finish.set()
        await asyncio.wait_for(task1, 5)

    # A second connection arriving during chat.finish waits for the thread lock
    # before checking idleness and reading the newly committed assistant turn.
    monkeypatch.setattr(chat, "history", original_history)
    monkeypatch.setattr(profiles, "build", lambda _: FakeModel())
    tid2 = await thread(db)
    inside_closing = asyncio.Event()
    release_closing = asyncio.Event()

    class HoldFinishHook:
        async def opening(self, conn, prepared):
            pass

        async def closing(self, conn, prepared, message):
            inside_closing.set()
            await release_closing.wait()

    prepared_a = await answers.prepare_exchange(
        db.slug,
        tid2,
        MessageRequest(content="太陽能板如何發電？"),
        hooks=HoldFinishHook(),
        auto_title=False,
    )
    prepared_b = await answers.prepare(db.slug, tid2, MessageRequest(content="那它的缺點呢？"))
    task_a = asyncio.create_task(answers.answer(prepared_a))
    try:
        await asyncio.wait_for(inside_closing.wait(), 5)
        task_b = asyncio.create_task(answers._open(prepared_b))
        await asyncio.sleep(0.05)
        assert not task_b.done()
        release_closing.set()
        ex_a = await asyncio.wait_for(task_a, 5)
        history_b, _, assistant_b = await asyncio.wait_for(task_b, 5)
        assert [m.role for m in history_b] == ["user", "assistant"]
        assert history_b[1].id == ex_a.assistant_message.id
        assistant_b.status = "cancelled"
        await answers._close(prepared_b, assistant_b, {})
    finally:
        release_closing.set()
        if not task_a.done():
            await asyncio.wait_for(task_a, 5)


async def test_text_mode_without_terms_returns_empty_and_han_gives_terms(
    db: Sandbox, corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    for query in ("the and is to", "& | - ~ % $ ? { } ( ) , ;", "什麼？"):
        assert oracle_query(query) is None
        hybrid = await search(db.registry, db.slug, SearchRequest(query=query, mode="hybrid"))
        assert hybrid.mode == "vector"
        assert hybrid.hits
        text_only = await search(db.registry, db.slug, SearchRequest(query=query, mode="text"))
        assert text_only.mode == "text"
        assert text_only.hits == []

    async def fail_embed(self, text: str) -> list[float]:
        raise AssertionError("text mode must not embed queries")

    monkeypatch.setattr(FakeEmbedder, "embed_query", fail_embed)
    for query in ("the and is to", "& | - ~ % $ ? { } ( ) , ;", "什麼？"):
        text_only = await search(db.registry, db.slug, SearchRequest(query=query, mode="text"))
        assert text_only.mode == "text"
        assert text_only.hits == []

    for han_query in ("太陽能發電是什麼？", "太陽能", "中"):
        assert oracle_query(han_query) is not None
    han_result = await search(
        db.registry, db.slug, SearchRequest(query="太陽能發電是什麼？", mode="text")
    )
    assert han_result.mode == "text"
    assert han_result.hits
    assert all(h.text_rank is not None and h.vector_rank is None for h in han_result.hits)


async def test_text_query_nfc_combining_marks_and_case(db: Sandbox) -> None:
    import unicodedata

    from glm.retrieve.text import terms

    nfc_cafe = unicodedata.normalize("NFC", "café")
    nfd_cafe = unicodedata.normalize("NFD", "café")
    assert nfc_cafe != nfd_cafe
    await seed(
        db.registry,
        db.slug,
        [
            ("Turkish", "Flight schedule for İstanbul terminal."),
            ("Composed", f"Morning {nfc_cafe} espresso menu."),
            ("Decomposed", f"Evening {nfd_cafe} roast notes."),
            ("Combining", "Special token q\u0307uery appears here."),
            ("Split", "Unrelated q and uery words without mark."),
        ],
    )
    assert terms("İstanbul") == ["İstanbul"]
    assert terms(nfd_cafe) == [nfc_cafe]
    assert terms("q\u0307uery") == ["q\u0307uery"]

    turkish = await search(db.registry, db.slug, SearchRequest(query="İstanbul", mode="text"))
    assert [h.source.title for h in turkish.hits] == ["Turkish"]

    for q in (nfc_cafe, nfd_cafe):
        res = await search(db.registry, db.slug, SearchRequest(query=q, mode="text"))
        assert {h.source.title for h in res.hits} == {"Composed", "Decomposed"}
        texts = {h.source.title: h.chunk.text for h in res.hits}
        assert nfc_cafe in texts["Composed"]
        assert nfd_cafe in texts["Decomposed"]

    comb = await search(db.registry, db.slug, SearchRequest(query="q\u0307uery", mode="text"))
    assert [h.source.title for h in comb.hits] == ["Combining"]


async def test_text_query_finds_long_decomposed_word(db: Sandbox) -> None:
    import unicodedata

    composed = "é" * 22
    decomposed = unicodedata.normalize("NFD", composed)
    assert len(composed.encode()) == 44
    assert len(decomposed.encode()) == 66
    await seed(
        db.registry,
        db.slug,
        [("LongNFC", composed), ("LongNFD", decomposed)],
    )

    result = await search(db.registry, db.slug, SearchRequest(query=composed, mode="text"))
    texts = {hit.source.title: hit.chunk.text for hit in result.hits}
    assert texts == {"LongNFC": composed, "LongNFD": decomposed}


def test_long_decomposed_query_respects_byte_budget() -> None:
    import unicodedata

    from glm.retrieve.text import terms

    composed = "é" * 22
    decomposed = unicodedata.normalize("NFD", composed)
    prefixes = [f"w{i:02d}" + "x" * 61 for i in range(56)]
    exact = oracle_query(" ".join([*prefixes, "y" * 30, composed]))
    assert exact is not None and len(exact.encode()) == 3900
    assert "{" + decomposed + "}" in exact

    overflow = oracle_query(" ".join([*prefixes, "y" * 31, composed, "café"]))
    assert overflow is not None and len(overflow.encode()) <= 3900
    assert "{" + composed + "}" in overflow
    assert "{" + decomposed + "}" not in overflow
    assert "{café}" in overflow
    assert "{" + unicodedata.normalize("NFD", "café") + "}" in overflow
    assert terms("é" * 33) == []

    # The pre-existing cutoff for terms without an NFD variant is unchanged.
    ascii_terms = [f"w{i:02d}" + "x" * 61 for i in range(58)]
    ascii_query = oracle_query(" ".join([*ascii_terms, "z" * 12]))
    assert ascii_query is not None and "{" + "z" * 12 + "}" not in ascii_query
