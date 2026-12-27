"""Behavioral regressions discovered during the take-over (real Oracle, local HTTP)."""

import asyncio
import json
from datetime import timedelta

import pytest
from answer_data import seed
from ingest_support import http_peer
from learn_support import Sandbox, work

from glm.db.sql import execute, one, rows, transaction
from glm.dto import SourceCreate, SourceStatus, now
from glm.embed import estimate_tokens
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.learn import artifacts, feeds, model, service
from glm.learn.fetch import Fetcher
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy, RunInput
from glm.store import ingestion, jobs, learn, learn_content, sources, vectors


async def runtime(db: Sandbox, policy: Policy | None = None) -> Runtime:
    policy = policy or Policy(language="en")
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, policy)
        await jobs.enqueue(conn, "learn.test", {})
        job = await jobs.claim(conn, "takeover", 300, kinds=["learn.test"])
    assert job is not None
    return Runtime(JobContext(db.registry, db.slug, job), policy)


async def test_url_intake_always_uses_ingestion_fetch(db: Sandbox) -> None:
    requests = []

    def handler(path, body, headers):
        requests.append(path)
        if path == "/robots.txt":
            return 404, {}, b""
        return 200, {"Content-Type": "application/octet-stream"}, b"not extractable here"

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            created = await ingest.create(
                conn, SourceCreate(kind="url", origin_uri=base + "/page"), b"Original text."
            )
        await work(db)
        rt = await runtime(db)
        sid = created["source"]["id"]
        await service.refresh_source(rt, Fetcher(rt), {"id": sid, "origin_uri": base + "/page"})
        async with db.connection() as conn, transaction(conn):
            refreshed = await one(
                conn,
                "select payload from jobs where kind='source.ingest' "
                "and json_value(payload,'$.reason')='refresh'",
            )
            assert refreshed and refreshed["payload"]["raw_sha256"] is None
            candidate = await learn.candidate(
                conn,
                url=base + "/candidate",
                title="Candidate",
                snippet="",
                origin="watch",
                reason="watch_url",
                relevance=0.9,
            )
            assert candidate
            await learn.accept(conn, candidate["id"])
        before = len(requests)
        accepted = await service.accept_candidate(rt, candidate["id"])
        assert len(requests) == before  # ingestion owns all source downloads
        async with db.connection() as conn:
            job = await jobs.get(conn, accepted["job_id"])
            assert job and job.payload["raw_sha256"] is None
            assert job.payload["reason"] == "create"


async def test_conditional_check_reads_no_body_and_releases_failed_reservation(db: Sandbox) -> None:
    async def slow_peer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 9000000\r\nETag: "new"\r\n\r\n')
        await writer.drain()
        await reader.read()  # a headers-only request closes without waiting for the body
        writer.close()
        await writer.wait_closed()

    rt = await runtime(db)
    server = await asyncio.start_server(slow_peer, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        async with asyncio.timeout(3):
            doc = await Fetcher(rt).get(
                f"http://127.0.0.1:{port}/", robots=False, headers_only=True
            )
        assert doc.status == 200 and doc.data == b""
    finally:
        server.close()
        await server.wait_closed()

    def handler(path, body, headers):
        return 500, {}, b"failed"

    async with http_peer(handler) as base:
        for _ in range(3):
            with pytest.raises(Exception, match="fetch failed"):
                await Fetcher(rt).get(base, robots=False)
    async with db.connection() as conn:
        assert (await learn.usage(conn))["bytes"] == 0


async def test_invalid_overview_is_an_item_failure_and_is_not_billed_twice(db, monkeypatch):
    await seed(db.registry, db.slug, [("One", "Original evidence 😀𠮷.")])
    calls = []

    async def malformed(*args):
        calls.append(1)
        return '{"summary":"ok","topics":null,"questions":null}'

    monkeypatch.setattr(model, "complete", malformed)
    for _ in range(2):
        result = await artifacts.overview(await runtime(db))
        assert result["errors"] and result["overview_updated"] is False
    assert len(calls) == 1


async def test_transient_question_failure_does_not_retire_the_text(db, monkeypatch):
    await seed(db.registry, db.slug, [("One", "Original evidence 😀𠮷.")])

    async def unavailable(*args):
        raise TimeoutError("temporarily unavailable")

    monkeypatch.setattr(model, "complete", unavailable)
    rt = await runtime(db, Policy(quality_questions=1))
    # Quality's generated run id must reference a real run.
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "insert into learn_runs(id,request_job_id,state,policy,options) "
            "values(:id,:job,'running',:p,:o)",
            {"id": rt.owner, "job": rt.owner, "p": rt.policy.model_dump(), "o": {}},
        )
    result = await artifacts.quality(rt, rt.owner, None)
    assert result["errors"]
    async with db.connection() as conn:
        retired = await rows(conn, "select * from learn_questions where retired_reason is not null")
        assert not retired


async def test_old_grounded_answer_cannot_close_new_gap(db: Sandbox) -> None:
    from glm.store import chat

    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        # Message ids need existing rows for the FK; use a real answer thread.
        thread = await chat.create_thread(conn)
        from glm.answer.service import Answers
        from glm.answer.types import MessageRequest
    answer = await Answers(db.registry).answer(
        await Answers(db.registry).prepare(
            db.slug, thread.id, MessageRequest(content="What is the thermal limit?")
        )
    )
    mid = answer.assistant_message.id
    vector = [1.0] + [0.0] * (active.dims - 1)
    async with db.connection() as conn, transaction(conn):
        gap = await learn_content.observe_gap(
            conn,
            {
                "id": mid,
                "question": "What is the thermal limit?",
                "gap": "Missing limit",
                "created_at": now(),
            },
            vector,
            active,
            0.88,
        )
        await execute(conn, "delete from learn_gap_messages where message_id=:id", {"id": mid})
        matched = await learn_content.answer_gap(
            conn,
            {
                "id": mid,
                "created_at": now() - timedelta(days=2),
            },
            vector,
            active,
            0.88,
        )
        assert matched is None
        assert (await learn.get(conn, "gaps", gap["id"]))["state"] == "open"


def test_full_prompt_token_estimate_and_non_feed_rejection() -> None:
    data = {
        "title": "來源",
        "passages": [
            {
                "id": "A" * 26,
                "source_id": "B" * 26,
                "version": 1,
                "char_start": 0,
                "char_end": 3,
                "text_content": "😀𠮷字",
                "token_estimate": 3,
            }
        ],
    }
    payload = json.dumps({"task": "guide", "language": "zh-Hant", "data": data}, ensure_ascii=False)
    assert model._estimate_input_tokens(data, payload) == estimate_tokens(model.SYSTEM + payload)
    with pytest.raises(ValueError, match="feed"):
        feeds.entries(b"<html><body>Not a feed</body></html>", "https://example.org/", 50)


def test_json_with_quoted_fences_is_parsed_as_the_outer_object() -> None:
    value = {
        "summary": "Code sample ```json {} ``` in a quoted passage.",
        "key_points": [],
        "questions": [],
    }
    assert model.parse_model_json(json.dumps(value)) == value


async def test_digest_synthesis_has_only_cited_statements_and_skips_missing_channels(
    db, monkeypatch
):
    from learn_support import run

    from glm.learn import digest

    await seed(db.registry, db.slug, [("臺北更新", "臺北遮蔭路線延長至捷運站😀𠮷。")])
    monkeypatch.setattr(digest, "discover", lambda: {})
    calls = []

    async def scripted(_model, _system, turns, _options):
        assert (await db.registry.pool(db.slug)).busy == 0
        payload = json.loads(turns[0].content)
        calls.append(payload)
        return '{"statements":[{"text":"遮蔭路線現在延伸至捷運站。","references":[1]}]}'

    monkeypatch.setattr(model, "complete", scripted)
    result = await run(
        db,
        Policy(
            watches=False,
            gaps=False,
            guides=False,
            overview=False,
            quality=False,
            language="zh-Hant",
        ),
        force_digest=True,
    )
    assert len(calls) == 1 and calls[0]["task"] == "digest"
    async with db.connection() as conn:
        source = await sources.get(conn, result["digest_source_id"])
        assert source and source.provenance == "derived" and source.enabled is False
        text = (await ingestion.version(conn, source.id))["text_content"]
        assert "遮蔭路線現在延伸至捷運站" in text and "/passage?source=" in text
        assert not await one(conn, "select id from jobs where kind='channel.notify'")
    for raw in (
        {"statements": [{"text": "Uncited", "references": []}]},
        {"statements": [{"text": "Invented source", "references": [7]}]},
    ):
        with pytest.raises(ValueError, match="cite"):
            digest.checked_digest(raw, [{"ref": 1}])


async def test_backlog_zero_budget_is_blocked_and_missing_tokens_are_estimated(db: Sandbox) -> None:
    await seed(db.registry, db.slug, [("One", "Text 😀𠮷."), ("Two", "Other text.")])
    async with db.connection() as conn:
        backlog = await learn_content.backlog_summary(conn, Policy(model_calls=0))
        assert backlog["estimated_days"] is None
        assert backlog["minimum_daily_tokens"] > 10
        backlog = await learn_content.backlog_summary(conn, Policy(model_tokens=10))
        assert backlog["estimated_days"] is None


def test_changed_excerpt_finds_later_edits_in_unicode_codepoints() -> None:
    opening = "Same opening. " * 50
    old = opening + "Old measurement 😀𠮷."
    new = opening + "New measurement 😀𠮷."
    passages = [{"id": "p", "text_content": new, "char_start": 0, "char_end": len(new)}]
    _, start, end, quote = learn_content._first_changed_excerpt(new, old, passages)
    assert "New measurement" in quote and quote == new[start:end]
    # Deleting a later paragraph still locates the change, not the unchanged introduction.
    old = opening + "\n\nRemoved paragraph.\n\nRetained final paragraph 😀𠮷."
    new = opening + "\n\nRetained final paragraph 😀𠮷."
    passages[0].update(text_content=new, char_end=len(new))
    _, start, end, quote = learn_content._first_changed_excerpt(new, old, passages)
    assert "Retained final" in quote and quote == new[start:end]
    prefix = "Earlier passage 😀𠮷.\n\n"
    old = prefix + opening + "Old measurement."
    new = prefix + opening + "New measurement."
    passages = [
        {
            "id": "p2",
            "text_content": new[len(prefix) :],
            "char_start": len(prefix),
            "char_end": len(new),
        }
    ]
    _, start, end, quote = learn_content._first_changed_excerpt(new, old, passages)
    assert "New measurement" in quote and quote == new[start:end]


async def test_terminal_runs_count_once_and_pause_schedule(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        await learn.configure(conn, Policy())
        for count in range(1, 4):
            receipt = await learn.request_run(conn, RunInput())
            claimed = await jobs.claim(conn, "scheduler-test", 300, kinds=["learn.run"])
            assert claimed and receipt.id == claimed.id
            run = await learn.start_run(conn, claimed)
            assert run
            await jobs.complete(conn, claimed, {})
            await learn.fail_run(conn, run["id"], "permanent failure")
            await learn.fail_run(conn, run["id"], "same failure repeated")
            state = await learn.schedule_status(conn)
            assert state["failures"] == count
            assert state["paused"] is (count == 3)
        assert not await learn.is_scheduled(conn)
        await learn.configure(conn, Policy())
        assert await learn.is_scheduled(conn)
        assert (await learn.schedule_status(conn))["failures"] == 0


@pytest.mark.parametrize("status", ["failed", "pending"])
async def test_accept_retry_requeues_failed_source(db: Sandbox, status: SourceStatus) -> None:
    rt = await runtime(db)
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="url", origin_uri="https://example.org/retry")
        )
        await sources.set_status(conn, source.id, status, "Try again")
        item = await learn.candidate(
            conn,
            url=source.origin_uri or "",
            title="Retry",
            snippet="",
            origin="watch",
            reason="watch_url",
            relevance=0.9,
        )
        # candidate() deduplicates existing sources; create before marking its link as failed.
        if item is None:
            from glm.dto import new_id

            item = {"id": new_id()}
            await execute(
                conn,
                "insert into learn_inbox(id,url,url_hash,origin,reason,relevance) "
                "values(:id,:url,:hash,'watch','watch_url',.9)",
                {
                    "id": item["id"],
                    "url": source.origin_uri,
                    "hash": learn.url_hash(source.origin_uri or ""),
                },
            )
        await learn.accept(conn, item["id"])
    result = await service.accept_candidate(rt, item["id"])
    assert result.get("job_id")
    async with db.connection() as conn:
        job = await jobs.get(conn, result["job_id"])
        assert job and job.kind == "source.ingest" and job.payload["raw_sha256"] is None


async def test_due_source_filter_precedes_limit(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        for index in range(3):
            source = await sources.create(
                conn, SourceCreate(kind="url", origin_uri=f"https://example.org/{index}")
            )
            await sources.set_status(conn, source.id, "ready")
            await execute(
                conn,
                "update sources set last_checked_at=:at,metadata=:meta where id=:id",
                {
                    "id": source.id,
                    "at": now() - timedelta(days=10 - index),
                    "meta": {
                        "learn": {
                            "next_check_at": (
                                now() + timedelta(days=3)
                                if index < 2
                                else now() - timedelta(days=1)
                            ).isoformat()
                        }
                    },
                },
            )
    rt = await runtime(db, Policy(max_items=1))
    fetched = []

    async def refresh(rt, fetcher, source, interval_hours=24):
        fetched.append(source["origin_uri"])
        return {"source_id": source["id"]}

    from unittest.mock import patch

    with patch.object(service, "refresh_source", refresh):
        await service.run_watch(
            rt,
            Fetcher(rt),
            {
                "id": "builtin:sources",
                "kind": "sources",
                "config": {"target": "", "interval_hours": 24},
            },
        )
    assert fetched == ["https://example.org/2"]


async def test_candidate_failure_is_visible_and_retries_an_unchanged_feed(db, monkeypatch):
    from glm.learn import stages
    from glm.learn.settings import WatchInput

    failing = True
    original = service.for_set

    class RetryEmbedder:
        async def embed_query(self, text):
            if failing and text.startswith("Bad"):
                raise TimeoutError("Embedding temporarily unavailable")
            return await delegate.embed_query(text)

    async with db.connection() as conn:
        active = await vectors.active(conn)
    delegate = original(db.registry, db.slug, active)
    monkeypatch.setattr(service, "for_set", lambda *args: RetryEmbedder())

    def handler(path, body, headers):
        if path == "/robots.txt":
            return 404, {}, b""
        if headers.get("if-none-match"):
            return 304, {"ETag": '"unchanged"'}, b""
        return (
            200,
            {"ETag": '"unchanged"'},
            (
                b"<rss><channel><item><title>Bad</title><link>https://example.org/bad</link>"
                b"</item><item><title>Good</title><link>https://example.org/good</link>"
                b"</item></channel></rss>"
            ),
        )

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            watch = await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/feed"))
        first = await stages.watches(await runtime(db), watch["id"])
        assert len(first["errors"]) == 1 and first["candidates"] == 1
        async with db.connection() as conn:
            assert (await learn.get(conn, "watches", watch["id"]))["last_error"]
        failing = False
        second = await stages.watches(await runtime(db), watch["id"])
        assert second["candidates"] == 1 and not second["errors"]


async def test_robots_validators_cannot_turn_a_denial_into_permission(db: Sandbox) -> None:
    requests = []

    def handler(path, body, headers):
        requests.append(path)
        if path == "/robots.txt":
            if headers.get("if-none-match"):
                return 304, {"ETag": '"robots-v1"'}, b""
            return 200, {"ETag": '"robots-v1"'}, b"User-agent: *\nDisallow: /private\n"
        return 200, {}, b"Forbidden content"

    async with http_peer(handler) as base:
        for _ in range(2):
            rt = await runtime(db)
            with pytest.raises(Exception, match="robots.txt disallows"):
                await Fetcher(rt).get(base + "/private")
    assert "/private" not in requests


async def test_feed_body_is_retried_after_interrupted_processing(db: Sandbox) -> None:
    from glm.learn.settings import WatchInput

    def handler(path, body, headers):
        if path == "/robots.txt":
            return 404, {}, b""
        if headers.get("if-none-match"):
            return 304, {"ETag": '"feed-v1"'}, b""
        return (
            200,
            {"ETag": '"feed-v1"'},
            (
                b"<rss><channel><item><title>New source</title>"
                b"<link>https://example.org/new</link></item></channel></rss>"
            ),
        )

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            watch = await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/feed"))
        first = await runtime(db)
        await Fetcher(first).get(base + "/feed")  # process stops before suggesting/checking watch
        second = await runtime(db)
        result = await service.run_watch(second, Fetcher(second), watch)
        assert result["candidates"] == 1


@pytest.mark.parametrize("cancelled", [False, True])
async def test_source_probe_cannot_hide_an_unapplied_update(db: Sandbox, cancelled: bool) -> None:
    def handler(path, body, headers):
        if path == "/robots.txt":
            return 404, {}, b""
        return (304 if headers.get("if-none-match") else 200), {"ETag": '"new"'}, b"New text"

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            created = await ingest.create(
                conn, SourceCreate(kind="url", origin_uri=base + "/source"), b"Old text"
            )
        await work(db)
        sid = created["source"]["id"]
        first = await runtime(db)
        await Fetcher(first).get(base + "/source", headers_only=True)
        if cancelled:
            async with db.connection() as conn, transaction(conn):
                await learn.checked_source_refresh(conn, sid, 24, "Ingestion cancelled")
        second = await runtime(db)
        result = await service.refresh_source(second, Fetcher(second), {"id": sid})
        assert result.get("job_id"), result
