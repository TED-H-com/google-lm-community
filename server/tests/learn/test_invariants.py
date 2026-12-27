import asyncio
import json

import httpx
import oracledb
import pytest
from answer_data import seed
from ingest_support import http_peer
from learn_support import Sandbox, run, work

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate, TokenCreate, now
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.jobs.handlers import learn as handlers
from glm.learn import feeds, stages
from glm.learn.model import checked_guide
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy, WatchInput
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import chat, ingestion, jobs, learn, learn_content, sources, tokens, vectors


async def ask(db: Sandbox, question: str, source_ids: list[str] | None = None):
    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
    answers = Answers(db.registry)
    prepared = await answers.prepare(
        db.slug, thread.id, MessageRequest(content=question, source_ids=source_ids)
    )
    return await answers.answer(prepared)


async def test_gap_clustering_resolution_and_no_self_evidence(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = "What is the ZX741 calibration interval?"
    # Even an enabled model-written source which looks like the answer cannot close the gap.
    async with db.connection() as conn, transaction(conn):
        derived = await ingest.create(
            conn,
            SourceCreate(
                kind="note",
                title="Learning digest",
                provenance="derived",
                enabled=True,
                metadata={"managed_by": "learn"},
            ),
            b"ZX741 calibration interval is daily.",
        )
    await work(db)
    first, second = await ask(db, question), await ask(db, question)
    assert first.assistant_message.evidence == "none"
    assert all(c.provenance != "original" for c in second.assistant_message.citations)
    hits = await search(db.registry, db.slug, SearchRequest(query=question, include_derived=False))
    assert not hits.hits

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        return 200, {"Content-Type": "text/plain"}, b"ZX741 calibration interval is every 90 days."

    async with http_peer(handler) as base:
        monkeypatch.setenv(
            "GLM_LEARN_FAKE_RESULTS",
            json.dumps(
                [
                    {
                        "url": base + "/manual",
                        "title": "ZX741 calibration manual",
                        "snippet": "Calibration interval",
                    }
                ]
            ),
        )
        result = await run(db, Policy(guides=False, overview=False, quality=False, language="en"))
        assert result["report"]["gaps_collected"] == 2
        async with db.connection() as conn:
            gaps = (await learn.listing(conn, "gaps"))["items"]
            assert len(gaps) == 1 and gaps[0]["asked_count"] == 2
            assert gaps[0]["state"] == "candidates"
            candidate = (await learn.listing(conn, "inbox"))["items"][0]
            assert candidate["gap_id"] == gaps[0]["id"]
        async with db.connection() as conn, transaction(conn):
            await learn.accept(conn, candidate["id"])
        await work(db)
        resolved = await run(db)
        assert len(resolved["report"]["resolved"]) == 1
        async with db.connection() as conn:
            assert (await learn.get(conn, "gaps", gaps[0]["id"]))["state"] == "source_added"
            text = (await ingestion.version(conn, resolved["digest_source_id"]))["text_content"]
            assert "ZX741" in text and "ask again" in text
            cand_source_id = (await learn.get(conn, "inbox", candidate["id"]))["source_id"]
        answered = await ask(db, question, source_ids=[cand_source_id])
        assert answered.assistant_message.evidence == "grounded"
        assert all(
            c.provenance == "original" and c.source_id != derived["source"]["id"]
            for c in answered.assistant_message.citations
        )
        closed = await run(db)
        assert closed["report"].get("gaps_answered") == 1
        async with db.connection() as conn:
            assert (await learn.get(conn, "gaps", gaps[0]["id"]))["state"] == "answered"


@pytest.mark.parametrize(
    "resource", ["model_calls", "model_tokens", "pages_fetched", "bytes", "new_sources"]
)
async def test_hard_budget_stops_cleanly(db: Sandbox, resource: str) -> None:
    policy = Policy(language="en", gaps=False, overview=False, quality=False)
    if resource in {"model_calls", "model_tokens"}:
        await seed(db.registry, db.slug, [("Evidence", "Original evidence has no substitutes.")])
        policy = policy.model_copy(update={resource: 0})
        result = await run(db, policy)
    else:

        def handler(path: str, body: bytes, headers: dict[str, str]):
            return (
                (404, {}, b"")
                if path == "/robots.txt"
                else (200, {"Content-Type": "text/plain"}, b"Original outside evidence.")
            )

        async with http_peer(handler) as base:
            async with db.connection() as conn, transaction(conn):
                await learn.add_watch(
                    conn,
                    WatchInput(
                        kind="feed" if resource == "bytes" else "url",
                        target=base + "/page",
                        auto_accept=True,
                        relevance_threshold=0,
                    ),
                )
            policy = policy.model_copy(update={"megabytes" if resource == "bytes" else resource: 0})
            result = await run(db, policy)
    assert result["state"] == "budget", result
    assert result["report"]["budget"] == resource
    async with db.connection() as conn:
        usage = await learn.usage(conn)
        assert usage.get(resource, 0) == 0
        text = (await ingestion.version(conn, result["digest_source_id"]))["text_content"]
        assert "Daily budget reached" in text


async def test_auto_accept_cap_and_duplicates(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(path: str, body: bytes, headers: dict[str, str]):
        return (
            (404, {}, b"")
            if path == "/robots.txt"
            else (200, {"Content-Type": "text/plain"}, b"Same document at multiple URLs.")
        )

    async with http_peer(handler) as base:
        monkeypatch.setenv(
            "GLM_LEARN_FAKE_RESULTS",
            json.dumps([{"url": base + f"/item{i}", "title": f"Item {i}"} for i in range(3)]),
        )
        async with db.connection() as conn, transaction(conn):
            watch = await learn.add_watch(
                conn,
                WatchInput(
                    kind="query",
                    target="documents",
                    auto_accept=True,
                    relevance_threshold=0,
                    daily_cap=1,
                ),
            )
        policy = Policy(gaps=False, guides=False, overview=False, quality=False)
        await run(db, policy)
        async with db.connection() as conn:
            candidates = (await learn.listing(conn, "inbox"))["items"]
        accepted = [c for c in candidates if c["state"] == "accepted"]
        assert len(accepted) == 1
        others = [c for c in candidates if c["state"] == "new"]
        async with db.connection() as conn, transaction(conn):
            await learn.reject(conn, others[0]["id"])
            await learn.accept(conn, others[1]["id"])
        await work(db)
        await run(db, watch_id=watch["id"])
        async with db.connection() as conn:
            assert (await learn.get(conn, "inbox", others[1]["id"]))["source_id"] == accepted[0][
                "source_id"
            ]
            assert (await learn.get(conn, "inbox", others[0]["id"]))["state"] == "rejected"
            assert len((await learn.listing(conn, "inbox"))["items"]) == 3
            assert (await learn.usage(conn))["new_sources"] == 1


async def claim(db: Sandbox, kind: str) -> JobContext:
    async with db.connection() as conn, transaction(conn):
        job = await jobs.claim(conn, "learn-test", 60, kinds={kind})
    assert job is not None
    return JobContext(db.registry, db.slug, job)


async def test_two_runs_and_daily_reservations_serialize(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "learn.run", {})
        await jobs.enqueue(conn, "learn.run", {})
    a, b = await claim(db, "learn.run"), await claim(db, "learn.run")
    result = await asyncio.gather(handlers.run(a, {}), handlers.run(b, {}))
    assert sum("run_id" in x for x in result) == 1

    async def reserve() -> bool:
        try:
            async with db.connection() as conn, transaction(conn):
                await learn.reserve(conn, Policy(model_calls=1), {"model_calls": 1})
            return True
        except learn.BudgetExceeded:
            return False

    assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
    async with db.connection() as conn:
        assert len((await learn.listing(conn, "runs"))["items"]) == 1
        assert (await learn.usage(conn))["model_calls"] == 1


async def test_crash_after_effects_resumes_without_duplicate_or_refetch(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = []

    def handler(path: str, body: bytes, headers: dict[str, str]):
        requests.append(path)
        if path == "/robots.txt":
            return 404, {}, b""
        return (
            200,
            {"Content-Type": "application/feed+json"},
            json.dumps(
                {
                    "version": "https://jsonfeed.org/version/1",
                    "items": [{"url": "https://example.org/a", "title": "A"}],
                }
            ).encode(),
        )

    original = stages.execute_stage
    crashed = False

    async def crash(runtime: Runtime, run_row: dict):
        nonlocal crashed
        result = await original(runtime, run_row)
        if learn.STAGES[run_row["stage"]] == "watches" and not crashed:
            crashed = True
            raise RuntimeError("simulated crash after committed watch")
        return result

    monkeypatch.setattr(stages, "execute_stage", crash)
    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/feed"))
        result = await run(db, Policy(gaps=False, guides=False, quality=False, overview=False))
    assert crashed and result["state"] == "completed"
    assert requests.count("/feed") == 1
    async with db.connection() as conn:
        assert len((await learn.listing(conn, "inbox"))["items"]) == 1
        retry = await one(conn, "select max(attempts) attempts from jobs where kind='learn.step'")
        assert retry and retry["attempts"] == 2


async def test_stale_attempt_cannot_publish(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "learn.run", {})
    ctx = await claim(db, "learn.run")
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, ctx.job.id)
    with pytest.raises(jobs.LeaseLost):
        await Runtime(ctx, Policy()).reserve(model_calls=1)
    async with db.connection() as conn:
        assert not await learn.usage(conn)


def test_citations_are_exact_original_codepoint_ranges() -> None:
    text = "開頭😀𠮷：確切的原始引文。"
    raw = {
        "summary": "導覽",
        "key_points": [
            {"text": "Supported", "chunk_id": "c", "quote": "😀𠮷：確切"},
            {"text": "Fabricated", "chunk_id": "c", "quote": "not present"},
            {"text": "Unknown", "chunk_id": "fake", "quote": "引文"},
        ],
    }
    guide = checked_guide(
        raw, [{"id": "c", "source_id": "s", "version": 2, "char_start": 7, "text_content": text}]
    )
    assert guide["dropped_citations"] == 2
    cite = guide["key_points"][0]["citation"]
    assert cite["char_start"] == 9 and cite["char_end"] == 14
    assert ("前" * 7 + text)[cite["char_start"] : cite["char_end"]] == cite["quote"]


@pytest.mark.parametrize(
    "data",
    [
        b"<rss><channel><item><link>/a</link><title>A</title></item></channel></rss>",
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>'
        b'<link href="/a"/></entry></feed>',
        b'{"items":[{"url":"/a","title":"A"}]}',
    ],
)
def test_feed_formats(data: bytes) -> None:
    result = feeds.entries(data, "https://example.org/feed", 10)
    assert result[0].url == "https://example.org/a" and result[0].title == "A"


def test_feed_xml_entities_and_sitemap_scope() -> None:
    with pytest.raises(ValueError):
        feeds.entries(
            b'<!DOCTYPE rss [<!ENTITY e SYSTEM "file:///etc/passwd">]><rss/>',
            "https://example.org",
            5,
        )
    result = feeds.entries(
        b"<urlset><url><loc>https://example.org/docs/a</loc></url><url><loc>https://example.org.evil/docs/a</loc></url></urlset>",
        "https://example.org",
        5,
        sitemap=True,
        prefix="https://example.org/docs/",
    )
    assert len(result) == 1


async def test_api_scope_and_settings_and_cli(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        read = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        write = await tokens.create(conn, TokenCreate(name="writer", scopes=["read", "write"]))
    app = create_app(registry=db.registry)
    base = "/api/v1/notebooks/test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.headers["Authorization"] = "Bearer " + read.token
        assert (await client.get(base + "/watches")).status_code == 200
        assert (await client.post(base + "/learn/run", json={})).status_code == 403
        client.headers["Authorization"] = "Bearer " + write.token
        saved = await client.put(
            base + "/learn/settings", json={"daily_at": "08:30", "timezone": "Asia/Taipei"}
        )
        assert saved.status_code == 200, saved.text
        invalid = await client.post(
            base + "/watches", json={"kind": "url", "target": "file:///etc/passwd"}
        )
        assert invalid.status_code == 422
        watch = await client.post(
            base + "/watches", json={"kind": "query", "target": "臺灣 research"}
        )
        assert watch.status_code == 201
        assert (await client.get(base + "/quality")).json() == {"items": [], "next_cursor": None}
        assert (await client.get(base + "/learn/overview")).json() == {"overview": None}
        assert (await client.delete(base + "/watches/" + watch.json()["id"])).status_code == 204
    from test_cli import invoke

    result = await invoke(db, "learn", "status", "test")
    assert result["settings"]["timezone"] == "Asia/Taipei"
    quality = await invoke(db, "quality", "test")
    assert quality["items"] == []


async def test_sources_watch_cadence_housekeeping_and_evidence_ranges(db: Sandbox) -> None:
    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        return (
            200,
            {"Content-Type": "text/plain", "Last-Modified": "Tue, 10 Nov 2026 00:00:00 GMT"},
            "新的證據😀𠮷。".encode(),
        )

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            result = await ingest.create(
                conn, SourceCreate(kind="url", origin_uri=base + "/page"), "舊的證據。".encode()
            )
            watch = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
        await work(db)
        sid = result["source"]["id"]
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update sources set last_checked_at=systimestamp-interval '2' hour where id=:id",
                {"id": sid},
            )
        await run(
            db,
            Policy(guides=False, quality=False, gaps=False, overview=False),
            watch_id=watch["id"],
        )
        async with db.connection() as conn:
            assert (await ingestion.detail(conn, sid))["current_version"] == 2
            evidence = await learn_content.evidence(conn, sid, 2, 4, 6)
            assert evidence["text"] == "😀𠮷"
        async with db.connection() as conn, transaction(conn):
            candidate = await learn.candidate(
                conn,
                url="https://example.org/expired",
                title="Old",
                snippet="",
                origin="watch",
                reason="watch_feed",
                relevance=0,
            )
            assert candidate
            await execute(
                conn,
                "update learn_inbox set created_at=systimestamp-interval '40' day where id=:id",
                {"id": candidate["id"]},
            )
            await sources.soft_delete(conn, sid)
            await execute(
                conn,
                "update sources set deleted_at=systimestamp-interval '40' day where id=:id",
                {"id": sid},
            )
        cleaned = await run(db)
        assert cleaned["report"]["storage"]["expired"] == 1
        assert cleaned["report"]["storage"]["purged"] == 1
        async with db.connection() as conn:
            assert await sources.get(conn, sid, include_deleted=True) is None


async def test_robots_and_ssrf_guard_and_backoff(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    visited = []

    def handler(path: str, body: bytes, headers: dict[str, str]):
        visited.append(path)
        return 200, {"Content-Type": "text/plain"}, b"User-agent: *\nDisallow: /blocked"

    async with http_peer(handler) as base:
        async with db.connection() as conn, transaction(conn):
            blocked = await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/blocked"))
        await run(db, Policy(gaps=False, guides=False, quality=False, overview=False))
        assert "/blocked" not in visited
        async with db.connection() as conn:
            watch = await learn.get(conn, "watches", blocked["id"])
            assert "robots.txt" in watch["last_error"] and watch["failures"] == 1
            assert watch["next_check_at"] > now()
        monkeypatch.setenv("GLM_ALLOW_PRIVATE_URLS", "false")
        await run(db, watch_id=blocked["id"])
        assert visited.count("/robots.txt") == 1
        async with db.connection() as conn:
            watch = await learn.get(conn, "watches", blocked["id"])
            assert "non-public address" in watch["last_error"]


async def test_quality_set_comparison_and_retirement(db: Sandbox) -> None:
    records = await seed(
        db.registry,
        db.slug,
        [
            ("Alpha", "Alpha quartz has a known crystal structure."),
            ("Beta", "Beta sensors measure ocean pressure."),
        ],
    )
    first = await run(db, Policy(gaps=False, language="en", quality_questions=2))
    async with db.connection() as conn:
        active_id = (await vectors.active(conn)).id
    async with oracledb.connect_async(**db.config.connect_args()) as conn:
        alternative = await vectors.create_set(conn, "fake", "comparison", 384)
    await run(db, embedding_set_id=alternative.id)
    async with db.connection() as conn:
        series = (await learn.listing(conn, "quality"))["items"]
        assert len(series) == 2 and series[0]["embedding_set_id"] == alternative.id
        assert series[0]["question_ids"] == series[1]["question_ids"]
        assert (await vectors.active(conn)).id == active_id
        assert first["report"]["quality"]["recall"] == 1
    async with db.connection() as conn, transaction(conn):
        await sources.soft_delete(conn, records[0][0].id)
    await run(db)
    async with db.connection() as conn:
        assert len(await learn_content.questions(conn, 30)) == 1
        # A known metric drop on exactly the same fixed question set raises an alert.
        qids = (await learn.listing(conn, "quality"))["items"][0]["question_ids"]
    extra = await run(db, Policy(quality=False, guides=False, gaps=False, overview=False))
    async with db.connection() as conn, transaction(conn):
        dropped = await learn_content.save_quality(conn, extra["id"], active_id, qids, 5, 0, 0, 0.2)
        assert dropped["alert"] == 1
