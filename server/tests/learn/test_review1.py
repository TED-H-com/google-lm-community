import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from answer_data import seed
from ingest_support import http_peer
from learn_support import Sandbox, run, work

import glm.dto
import glm.learn.digest
import glm.learn.service
import glm.store.schedules
from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate, now
from glm.ingest import service as ingest
from glm.jobs import scheduler
from glm.learn import model as learn_model
from glm.learn.settings import Policy, WatchInput
from glm.llm.base import Delta, Final, ModelError, Options, Turn
from glm.store import blobs, chat, ingestion, jobs, learn, learn_content, schedules, sources


async def ask(db: Sandbox, question: str, source_ids: list[str] | None = None):
    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
    answers = Answers(db.registry)
    prepared = await answers.prepare(
        db.slug, thread.id, MessageRequest(content=question, source_ids=source_ids)
    )
    return await answers.answer(prepared)


async def test_item1_bad_watches_and_ten_sources_do_not_stop_run(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "2")

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 200, {"Content-Type": "text/plain"}, b"User-agent: *\nDisallow: /src-2\n"
        if path == "/html-feed":
            return 200, {"Content-Type": "text/html"}, b"<html><body><p>Not XML<br></p></body>"
        if path == "/bad-sitemap":
            return 200, {"Content-Type": "text/plain"}, b"not xml at all <<<"
        if path == "/src-0":
            return 500, {"Content-Type": "text/plain"}, b"dead link"
        if path == "/src-1":
            return 200, {"Content-Type": "text/plain"}, b"x" * (3 * 1024 * 1024)
        if path.startswith("/src-"):
            idx = path.split("-")[-1]
            return (
                200,
                {"Content-Type": "text/plain"},
                f"Updated evidence for source {idx} 😀𠮷.".encode(),
            )
        return 404, {}, b""

    async with http_peer(handler) as base:
        source_ids: list[str] = []
        async with db.connection() as conn, transaction(conn):
            await learn.add_watch(conn, WatchInput(kind="feed", target=base + "/html-feed"))
            await learn.add_watch(conn, WatchInput(kind="sitemap", target=base + "/bad-sitemap"))
            sw = await learn.add_watch(conn, WatchInput(kind="sources", interval_hours=1))
            for i in range(10):
                created = await ingest.create(
                    conn,
                    SourceCreate(kind="url", title=f"Source {i}", origin_uri=f"{base}/src-{i}"),
                    f"Initial evidence for source {i}.".encode(),
                )
                source_ids.append(created["source"]["id"])
        await work(db)
        async with db.connection() as conn, transaction(conn):
            for sid in source_ids:
                await execute(
                    conn,
                    "update sources set metadata=json_transform(metadata, "
                    "remove '$.learn.next_check_at'), "
                    "last_checked_at=systimestamp-interval '2' hour"
                    " where id=:id",
                    {"id": sid},
                )
        result = await run(
            db,
            Policy(language="en", guides=False, overview=False, quality=False, gaps=False),
            force_digest=True,
            fail=False,
        )
        assert result["state"] == "completed", result
        assert result["digest_source_id"] is not None
        async with db.connection() as conn:
            watches = {
                w["config"]["target"]: w
                for w in (await learn.listing(conn, "watches"))["items"]
                if w["id"] != sw["id"]
            }
            for w in watches.values():
                assert w["last_error"] and w["failures"] == 1
                assert w["next_check_at"] > now()
            for i, sid in enumerate(source_ids):
                detail = await ingestion.detail(conn, sid)
                row = await sources.get(conn, sid)
                assert row is not None and row.last_checked_at is not None
                if i < 3:
                    assert detail["current_version"] == 1
                    err = detail["status_detail"] or (detail["metadata"].get("learn") or {}).get(
                        "last_error"
                    )
                    assert err, f"Source {i} missing error detail: {detail}"
                else:
                    assert detail["current_version"] == 2
            digest_text = (await ingestion.version(conn, result["digest_source_id"]))[
                "text_content"
            ]
            assert "## Errors" in digest_text


async def test_item1_model_failures_prose_json_and_failure_memory(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed(
        db.registry,
        db.slug,
        [
            ("S0 Raise", "First source raises an error during guide generation."),
            ("S1 Timeout", "Second source times out during guide generation."),
            ("S2 Prose", "Third source wraps JSON in prose and trailing commas."),
            ("S3 Invalid", "Fourth source returns an invalid guide object."),
        ],
    )
    by_title = {s.title: s.id for s, _ in seeded}
    call_counts: dict[str, int] = {}

    class ScriptedModel:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            import json

            payload = json.loads(turns[-1].content)
            task = payload["task"]
            data = payload["data"]
            label = data.get("title") or task
            call_counts[label] = call_counts.get(label, 0) + 1
            if label == "S0 Raise":
                raise RuntimeError("provider unavailable at 07:00")
            if label == "S1 Timeout":
                raise TimeoutError("model timed out")
            if label == "S2 Prose":
                p = data["passages"][0]
                cid = p["id"]
                quote = p["text_content"][:20]
                text = (
                    "Here is the requested guide:\n```json\n"
                    "{\n"
                    '  "summary": "Parsed from fenced block with trailing comma",\n'
                    '  "key_points": [\n'
                    f'    {{"text": "Valid point", "chunk_id": "{cid}", "quote": "{quote}",}},\n'
                    f'    {{"text": "Empty quote ignored", "chunk_id": "{cid}", "quote": ""}},\n'
                    "  ],\n"
                    '  "entities": [' + ", ".join(f'"E{i}"' for i in range(35)) + ",],\n"
                    "}\n```\nHope that helps!"
                )
                yield Delta(text)
                yield Final(text, "end_turn")
                return
            if label == "S3 Invalid":
                text = (
                    "Not a valid guide object: "
                    '```json\n{"summary": 12345, "key_points": "bad"}\n```'
                )
                yield Delta(text)
                yield Final(text, "end_turn")
                return
            if task == "overview":
                text = (
                    'Preface text {"summary": "Notebook overview",'
                    ' "topics": [], "questions": [],} trailing'
                )
            elif task == "question":
                ans = data["text_content"].split()[0]
                text = f'{{"question": "What is {ans}?", "answer": "{ans}",}}'
            else:
                text = '{"query": "rewritten"}'
            yield Delta(text)
            yield Final(text, "end_turn")

    monkeypatch.setattr(learn_model, "LearningFake", lambda _m: ScriptedModel())
    policy = Policy(language="en", watches=False, gaps=False, quality=False)
    first = await run(db, policy, force_digest=True)
    assert first["state"] == "completed", first
    assert first["digest_source_id"] is not None
    assert call_counts["S0 Raise"] == 1
    assert call_counts["S1 Timeout"] == 1
    assert call_counts["S2 Prose"] == 1
    assert call_counts["S3 Invalid"] == 1
    async with db.connection() as conn:
        g2 = await learn_content.guide(conn, by_title["S2 Prose"])
        assert g2 is not None
        assert g2["body"]["summary"] == "Parsed from fenced block with trailing comma"
        assert len(g2["body"]["key_points"]) == 1
        assert len(g2["body"]["entities"]) == 30
        g3 = await learn_content.guide(conn, by_title["S3 Invalid"])
        assert g3 is None or g3.get("last_error")
        digest_text = (await ingestion.version(conn, first["digest_source_id"]))["text_content"]
        assert "## Errors" in digest_text
        assert "S0 Raise" in digest_text or "provider unavailable" in digest_text
    # Next run retries transient errors, while repeatable validation failure stays cached.
    second = await run(db, policy, force_digest=True)
    assert second["state"] == "completed"
    assert call_counts["S0 Raise"] == 2
    assert call_counts["S1 Timeout"] == 2
    assert call_counts["S3 Invalid"] == 1


async def test_c11_only_repeatable_model_failures_are_cached(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed(
        db.registry,
        db.slug,
        [
            ("RateLimit", "Source one experiences a transient rate limit."),
            ("Timeout", "Source two experiences a transient timeout."),
            ("ConnFail", "Source three experiences a transient connection failure."),
            ("Server5xx", "Source four experiences a transient 503 response."),
            ("InvalidOut", "Source five receives a reply that fails validation."),
            ("Refused", "Source six has its input refused by the model."),
        ],
    )
    by_title = {s.title: s.id for s, _ in seeded}
    call_counts: dict[str, int] = {}

    class RecoveringModel:
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            payload = json.loads(turns[-1].content)
            task = payload["task"]
            data = payload["data"]
            label = data.get("title") or task
            call = call_counts[label] = call_counts.get(label, 0) + 1
            if call == 1:
                if label == "RateLimit":
                    raise ModelError(
                        "model_rate_limited", "Model rate limit reached; try again later."
                    )
                if label == "Timeout":
                    raise TimeoutError("model timed out")
                if label == "ConnFail":
                    raise ModelError(
                        "model_connection_error", "Could not connect to the model service."
                    )
                if label == "Server5xx":
                    raise ModelError(
                        "model_api_error", "Model service returned HTTP 503; try again later."
                    )
                if label == "InvalidOut":
                    bad = '{"summary": 12345, "key_points": "bad"}'
                    yield Delta(bad)
                    yield Final(bad, "end_turn")
                    return
                if label == "Refused":
                    raise ModelError("model_refusal", "The model declined this request.")
            if task == "guide":
                p = data["passages"][0]
                text = json.dumps(
                    {
                        "summary": f"Guide for {label}",
                        "key_points": [
                            {
                                "text": p["text_content"][:40],
                                "chunk_id": p["id"],
                                "quote": p["text_content"][:40],
                            }
                        ],
                        "questions": [],
                        "entities": [],
                        "topics": [label],
                    }
                )
            else:
                text = '{"summary": "Overview", "topics": [], "questions": []}'
            yield Delta(text)
            yield Final(text, "end_turn")

    monkeypatch.setattr(learn_model, "LearningFake", lambda _m: RecoveringModel())
    policy = Policy(
        language="en", watches=False, gaps=False, overview=False, quality=False, digest=False
    )
    first = await run(db, policy)
    assert first["state"] == "completed", first
    for label in by_title:
        assert call_counts[label] == 1

    second = await run(db, policy)
    assert second["state"] == "completed", second
    for transient in ("RateLimit", "Timeout", "ConnFail", "Server5xx"):
        assert call_counts[transient] == 2
        async with db.connection() as conn:
            guide = await learn_content.guide(conn, by_title[transient])
            assert guide is not None and guide.get("body") is not None
    for repeatable in ("InvalidOut", "Refused"):
        assert call_counts[repeatable] == 1
        async with db.connection() as conn:
            guide = await learn_content.guide(conn, by_title[repeatable])
            assert guide is None or guide.get("body") is None


async def test_item1_housekeeping_shared_joplin_blob_does_not_stop_run(db: Sandbox) -> None:
    shared_bytes = b"Shared bytes between soft-deleted source and Joplin resource."
    other_bytes = b"Unshared soft-deleted source bytes."
    async with db.connection() as conn, transaction(conn):
        s1 = (await ingest.create(conn, SourceCreate(kind="note", title="Shared"), shared_bytes))[
            "source"
        ]["id"]
        s2 = (await ingest.create(conn, SourceCreate(kind="note", title="Unshared"), other_bytes))[
            "source"
        ]["id"]
    await work(db)
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, shared_bytes, "text/plain")
        await execute(
            conn,
            """insert into joplin_files(path,parent_path,blob_sha256,sha256,byte_size,mtime_s,seq)
            values('.resource/r1','/',:sha,:sha,:n,1,1)""",
            {"sha": blob.sha256, "n": len(shared_bytes)},
        )
        for sid in (s1, s2):
            await sources.soft_delete(conn, sid)
            await execute(
                conn,
                "update sources set deleted_at=systimestamp-interval '40' day where id=:id",
                {"id": sid},
            )
    result = await run(
        db,
        Policy(
            language="en", watches=False, gaps=False, guides=False, overview=False, quality=False
        ),
        force_digest=True,
    )
    assert result["state"] == "completed", result
    async with db.connection() as conn:
        assert await sources.get(conn, s2, include_deleted=True) is None
        assert await one(conn, "select 1 n from blobs where sha256=:sha", {"sha": blob.sha256})


async def test_item2_seven_day_cadence_honours_intervals(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    day0 = datetime.now(UTC).replace(hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1)
    clock = [day0]
    current_day = [0]
    step_seconds_by_day = {1: 85, 2: 12, 3: 130, 4: 18, 5: 155, 6: 10, 7: 70}
    by_day: dict[int, list[str]] = {d: [] for d in range(1, 8)}

    def fake_now() -> datetime:
        return clock[0]

    for target_mod in (
        glm.dto,
        learn,
        learn_content,
        glm.learn.digest,
        glm.store.schedules,
    ):
        monkeypatch.setattr(target_mod, "now", fake_now)

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /\n"
        if current_day[0] >= 1 and path in {
            "/feed-12h",
            "/feed-24h",
            "/feed-48h",
            "/src-a",
            "/src-b",
        }:
            clock[0] = clock[0] + timedelta(seconds=step_seconds_by_day[current_day[0]])
            by_day[current_day[0]].append(path)
        if path.startswith("/feed-"):
            seq = len(by_day.get(current_day[0], []))
            xml = (
                "<rss version='2.0'><channel><title>Feed</title>"
                f"<item><title>Item {current_day[0]}</title>"
                f"<link>https://example.org{path}/{current_day[0]}-{seq}</link>"
                "<description>Cadence item</description></item></channel></rss>"
            )
            return 200, {"Content-Type": "application/rss+xml"}, xml.encode()
        if path in {"/src-a", "/src-b"}:
            return (
                200,
                {"Content-Type": "text/plain"},
                f"Content for {path} on day {current_day[0]}.".encode(),
            )
        return 404, {}, b""

    async with http_peer(handler) as base:
        policy = Policy(
            daily_at="07:00",
            timezone="UTC",
            language="en",
            guides=False,
            overview=False,
            quality=False,
            gaps=False,
            digest=False,
        )
        async with db.connection() as conn, transaction(conn):
            for name in ("src-a", "src-b"):
                await ingest.create(
                    conn,
                    SourceCreate(kind="url", title=name, origin_uri=f"{base}/{name}"),
                    f"Initial content for {name}.".encode(),
                )
        await work(db)
        # Advance to Day 1 07:00 and register the 12h, 24h, and 48h watches.
        clock[0] = day0 + timedelta(days=1)
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update sources set last_checked_at=:at", {"at": day0})
            await learn.configure(conn, policy)
            await learn.add_watch(
                conn, WatchInput(kind="feed", target=f"{base}/feed-12h", interval_hours=12)
            )
            await learn.add_watch(
                conn, WatchInput(kind="feed", target=f"{base}/feed-24h", interval_hours=24)
            )
            await learn.add_watch(
                conn, WatchInput(kind="feed", target=f"{base}/feed-48h", interval_hours=48)
            )
            await execute(
                conn,
                "update schedules set next_run_at=:at where name='learn.daily'",
                {"at": clock[0]},
            )

        for day in range(1, 8):
            current_day[0] = day
            day_start = day0 + timedelta(days=day)
            day_end = day_start + timedelta(days=1)
            while True:
                async with db.connection() as conn:
                    sched = next(
                        s for s in await schedules.list_schedules(conn) if s.name == "learn.daily"
                    )
                if sched.next_run_at >= day_end:
                    break
                clock[0] = max(clock[0], sched.next_run_at)
                async with db.connection() as conn, transaction(conn):
                    await execute(
                        conn,
                        "update schedules set next_run_at=systimestamp-interval '1' second"
                        " where name='learn.daily'",
                    )
                    ticked = await scheduler.tick(conn)
                    assert ticked == 1
                await work(db)

        assert [by_day[d].count("/feed-24h") for d in range(1, 8)] == [1, 1, 1, 1, 1, 1, 1]
        assert [by_day[d].count("/src-a") for d in range(1, 8)] == [2, 2, 2, 2, 2, 2, 2]
        assert [by_day[d].count("/src-b") for d in range(1, 8)] == [2, 2, 2, 2, 2, 2, 2]
        async with db.connection() as conn:
            refreshes = await one(
                conn,
                "select count(*) n from jobs where kind='source.ingest' "
                "and json_value(payload,'$.reason')='refresh'",
            )
        assert refreshes and refreshes["n"] == 14
        print(
            "CADENCE: 12h=14, 24h=7, 48h=4, two sources=7 refresh jobs each; "
            "each source check uses one headers-only probe and one ingestion fetch"
        )
        assert [by_day[d].count("/feed-12h") for d in range(1, 8)] == [2, 2, 2, 2, 2, 2, 2]
        assert [by_day[d].count("/feed-48h") for d in range(1, 8)] == [1, 0, 1, 0, 1, 0, 1]


async def test_item3_youtube_validators_and_discovery_blobs(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import glm.ingest.fetch
    import glm.jobs.handlers.ingest

    state = {
        "etag_mode": "v1",
        "page_text": "Initial version one evidence.",
        "same_bytes_calls": 0,
        "last_mod_headers": [],
    }
    base_ref = [""]

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /\n"
        if path.startswith("/watch"):
            vid = "cand" if "cand" in path else "exist"
            tracks = [{"baseUrl": f"{base_ref[0]}/timedtext-{vid}", "languageCode": "zh-TW"}]
            html = f'<html><script>"captionTracks":{json.dumps(tracks)}</script></html>'
            return 200, {"Content-Type": "text/html"}, html.encode()
        if path == "/timedtext-exist":
            xml = '<transcript><text start="1.0" dur="2.0">既有影片字幕證據😀</text></transcript>'
            return 200, {"Content-Type": "application/xml"}, xml.encode()
        if path == "/timedtext-cand":
            xml = '<transcript><text start="2.5" dur="3.0">候選影片字幕證據𠮷</text></transcript>'
            return 200, {"Content-Type": "application/xml"}, xml.encode()
        if path == "/feed":
            xml = (
                "<rss version='2.0'><channel><title>Video Feed</title>"
                "<item><title>YT Candidate</title>"
                "<link>https://www.youtube.com/watch?v=cand</link>"
                "<description>Video transcript</description></item></channel></rss>"
            )
            return 200, {"Content-Type": "application/rss+xml"}, xml.encode()
        if path == "/page-etag":
            inm = headers.get("if-none-match")
            if state["etag_mode"] == "304" and inm == '"v1"':
                return 304, {"ETag": '"v1"'}, b""
            if state["etag_mode"] == "weak-304" and inm in {'"v1"', 'W/"v1"'}:
                return 304, {"ETag": 'W/"v1"'}, b""
            etag = '"v2"' if state["etag_mode"] == "v2" else '"v1"'
            return (
                200,
                {"Content-Type": "text/plain", "ETag": etag},
                state["page_text"].encode(),
            )
        if path == "/page-same-bytes":
            state["same_bytes_calls"] += 1
            return 200, {"Content-Type": "text/plain"}, b"Static host ignoring validators."
        if path == "/page-lastmod":
            state["last_mod_headers"].append(headers.get("if-modified-since"))
            if headers.get("if-modified-since") == "Wed, 21 Oct 2026 07:28:00 GMT":
                return 304, {"Last-Modified": "Wed, 21 Oct 2026 07:28:00 GMT"}, b""
            return (
                200,
                {
                    "Content-Type": "text/plain",
                    "Last-Modified": "Wed, 21 Oct 2026 07:28:00 GMT",
                },
                b"Last-Modified only page.",
            )
        return 404, {}, b""

    real_fetch = glm.ingest.fetch.fetch

    async def routed_fetch(url: str, settings=None):
        if url.startswith("https://www.youtube.com"):
            url = base_ref[0] + url.removeprefix("https://www.youtube.com")
        return await real_fetch(url, settings)

    monkeypatch.setattr(glm.jobs.handlers.ingest, "fetch", routed_fetch)

    async with http_peer(handler) as base:
        base_ref[0] = base
        async with db.connection() as conn, transaction(conn):
            yt_src = (
                await ingest.create(
                    conn,
                    SourceCreate(
                        kind="url",
                        title="Existing YT",
                        origin_uri="https://www.youtube.com/watch?v=exist",
                    ),
                    None,
                )
            )["source"]["id"]
            etag_src = (
                await ingest.create(
                    conn,
                    SourceCreate(kind="url", title="ETag Page", origin_uri=f"{base}/page-etag"),
                    state["page_text"].encode(),
                )
            )["source"]["id"]
            same_src = (
                await ingest.create(
                    conn,
                    SourceCreate(
                        kind="url", title="Same Bytes", origin_uri=f"{base}/page-same-bytes"
                    ),
                    b"Static host ignoring validators.",
                )
            )["source"]["id"]
            lm_src = (
                await ingest.create(
                    conn,
                    SourceCreate(
                        kind="url", title="LastMod Page", origin_uri=f"{base}/page-lastmod"
                    ),
                    b"Last-Modified only page.",
                )
            )["source"]["id"]
            await learn.add_watch(conn, WatchInput(kind="feed", target=f"{base}/feed"))
        await work(db)

        async def count_sql(conn, sql: str) -> int:
            row = await one(conn, sql)
            assert row is not None
            return int(row["n"])

        refresh_jobs_sql = (
            "select count(*) n from jobs"
            " where kind='source.ingest' and json_value(payload,'$.reason')='refresh'"
        )
        blobs_sql = "select count(*) n from blobs"

        async with db.connection() as conn:
            blobs_before = await count_sql(conn, blobs_sql)
            assert (await ingestion.version(conn, yt_src))["text_content"] == "既有影片字幕證據😀"

        # First refresh seeds validators; 200 responses delegate the decision to ingestion.
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update sources set metadata=json_transform(metadata, "
                "remove '$.learn.next_check_at'), "
                "last_checked_at=systimestamp-interval '2' day",
            )
            jobs_before = await count_sql(conn, refresh_jobs_sql)
        res1 = await run(
            db,
            Policy(
                language="en", guides=False, overview=False, quality=False, gaps=False, digest=False
            ),
        )
        assert res1["state"] == "completed", res1
        async with db.connection() as conn:
            # All four sources enqueue URL ingestion; unchanged bytes still make no new version.
            jobs_after_1 = await count_sql(conn, refresh_jobs_sql)
            assert jobs_after_1 - jobs_before == 4
            # Discovery feed + robots.txt + 3 unchanged refreshes added 0 rows to blobs!
            assert await count_sql(conn, blobs_sql) == blobs_before
            assert (await ingestion.detail(conn, yt_src))["status"] == "ready"
            assert (await ingestion.version(conn, yt_src))["text_content"] == "既有影片字幕證據😀"

        # Accept the YouTube candidate from inbox and verify it gets its transcript.
        async with db.connection() as conn, transaction(conn):
            inbox = (await learn.listing(conn, "inbox"))["items"]
            yt_cand = next(x for x in inbox if "youtube.com" in x["url"])
            await learn.accept(conn, yt_cand["id"])
        await work(db)
        async with db.connection() as conn:
            cand_row = await learn.get(conn, "inbox", yt_cand["id"])
            assert cand_row["source_id"] is not None
            cand_ver = await ingestion.version(conn, cand_row["source_id"])
            assert cand_ver["text_content"] == "候選影片字幕證據𠮷"
            assert cand_ver["structure"]["segments"][0]["start_seconds"] == 2.5

        # 2) Second refresh: 304 with weak ETag W/"v1", 200 with ignored validators,
        # and If-Modified-Since on Last-Modified-only.
        state["etag_mode"] = "weak-304"
        async with db.connection() as conn, transaction(conn):
            for sid in (etag_src, same_src, lm_src):
                await execute(
                    conn,
                    "update sources set metadata=json_transform(metadata, "
                    "remove '$.learn.next_check_at'), "
                    "last_checked_at=systimestamp-interval '2' day where id=:id",
                    {"id": sid},
                )
            jobs_before_2 = await count_sql(conn, refresh_jobs_sql)
            blobs_before_2 = await count_sql(conn, blobs_sql)
        res2 = await run(
            db,
            Policy(
                language="en", guides=False, overview=False, quality=False, gaps=False, digest=False
            ),
        )
        assert res2["state"] == "completed", res2
        assert state["last_mod_headers"][-1] == "Wed, 21 Oct 2026 07:28:00 GMT"
        async with db.connection() as conn:
            jobs_after_2 = await count_sql(conn, refresh_jobs_sql)
            assert jobs_after_2 - jobs_before_2 == 1
            assert await count_sql(conn, blobs_sql) == blobs_before_2
            etag_ver = await ingestion.version(conn, etag_src)
            assert etag_ver["version"] == 1
            assert etag_ver["text_content"] == "Initial version one evidence."
            assert (await ingestion.version(conn, same_src))["version"] == 1
            assert (await ingestion.version(conn, lm_src))["version"] == 1

        # 3) Third refresh: changed URL source produces version 2.
        state["etag_mode"] = "v2"
        state["page_text"] = "Updated version two evidence 😀𠮷."
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update sources set metadata=json_transform(metadata, "
                "remove '$.learn.next_check_at'), "
                "last_checked_at=systimestamp-interval '2' day where id=:id",
                {"id": etag_src},
            )
        res3 = await run(
            db,
            Policy(
                language="en", guides=False, overview=False, quality=False, gaps=False, digest=False
            ),
        )
        assert res3["state"] == "completed", res3
        async with db.connection() as conn:
            etag_ver_2 = await ingestion.version(conn, etag_src)
            assert etag_ver_2["version"] == 2
            assert etag_ver_2["text_content"] == "Updated version two evidence 😀𠮷."


async def test_item4_budget_token_accounting_and_stage_order(db, monkeypatch):
    # 1) Fresh notebook: policy is disabled until schedule is saved; backlog summary is accurate.
    multi_section_md = "\n\n".join(
        f"## Section {i}\n\n" + (f"Evidence paragraph {i} with Taipei shade data 😀𠮷. " * 25)
        for i in range(1, 13)
    ).encode()
    async with db.connection() as conn, transaction(conn):
        pol0 = await learn.policy(conn)
        assert pol0.enabled is False
        assert await learn.is_scheduled(conn) is False
        s_multi = (
            await ingest.create(
                conn,
                SourceCreate(kind="file", title="Twelve Section Doc", media_type="text/markdown"),
                multi_section_md,
            )
        )["source"]["id"]
    await work(db)

    async with db.connection() as conn:
        batches = await learn_content.guide_batches(conn, s_multi, 1, 24000)
        assert len(batches) == 1
        assert len(batches[0]) >= 10
        backlog = await learn_content.backlog_summary(conn, Policy())
        assert backlog["sources_total"] == 1
        assert backlog["guides_pending"] == 1
        assert backlog["estimated_calls"] == 2  # 1 guide call + 1 overview call
        assert backlog["estimated_days"] == 1

    # 2) One guide call covers all >10 passages, refunds unused output tokens,
    # and gaps makes 0 model calls when GLM_SEARXNG_URL is unset.
    monkeypatch.setenv("GLM_LEARN_SEARCH_PROVIDER", "searxng")
    monkeypatch.delenv("GLM_SEARXNG_URL", raising=False)
    await ask(db, "What is the winter wind speed in Taipei?")
    res1 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=True,
            gaps=True,
            overview=False,
            quality=False,
            digest=False,
        ),
    )
    assert res1["state"] == "completed", res1
    assert res1["report"].get("guides") == 1
    assert res1["report"].get("gap_candidates") == 0
    assert res1["report"].get("search_configured") is False
    assert not res1["report"].get("errors")
    async with db.connection() as conn:
        usage1 = await learn.usage(conn)
        assert usage1["model_calls"] == 1
        # Full 1200 output reservation was refunded down to actual reply tokens (~120),
        # so total tokens are well under 9,000 (whereas old byte reservation was >19,000).
        assert 200 < usage1["model_tokens"] < 15000

    # 3) With a search provider, gap is searched at most 3 times (days apart), then rests.
    search_hits = {"calls": 0}

    def search_handler(path: str, body: bytes, headers: dict[str, str]):
        if path.startswith("/search"):
            search_hits["calls"] += 1
            return 200, {"Content-Type": "application/json"}, b'{"results":[]}'
        return 404, {}, b""

    async with http_peer(search_handler) as base:
        monkeypatch.setenv("GLM_SEARXNG_URL", base)
        for _ in range(1, 5):
            async with db.connection() as conn, transaction(conn):
                await execute(
                    conn,
                    "update knowledge_gaps set searched_at=systimestamp-interval '10' day",
                )
            res_gap = await run(
                db,
                Policy(
                    language="en",
                    watches=False,
                    guides=False,
                    gaps=True,
                    overview=False,
                    quality=False,
                    digest=False,
                ),
            )
            assert res_gap["state"] == "completed", res_gap
        # Even after 4 runs with backdated searched_at, search was attempted only 3 times!
        assert search_hits["calls"] == 3
        async with db.connection() as conn:
            gap_row = (await learn.listing(conn, "gaps"))["items"][0]
            assert gap_row["search_attempts"] == 3
            # Reopening the gap resets search_attempts to 0.
            async with transaction(conn):
                await learn.gap_state(conn, gap_row["id"], "open")
            reopened = await learn.get(conn, "gaps", gap_row["id"])
            assert reopened["search_attempts"] == 0

    # 4) Quality question verification failure is remembered for that passage and not retried.
    monkeypatch.delenv("GLM_SEARXNG_URL", raising=False)
    orig_complete = learn_model.complete
    question_calls = {"n": 0}

    async def bad_question_complete(model, system, turns, options):
        payload = json.loads(turns[0].content)
        if payload.get("task") == "question":
            question_calls["n"] += 1
            return '{"question": "Unverifiable question?", "answer": "substring not in passage"}'
        return await orig_complete(model, system, turns, options)

    monkeypatch.setattr(learn_model, "complete", bad_question_complete)
    res_q1 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=False,
            gaps=False,
            overview=False,
            quality=True,
            quality_questions=1,
            digest=False,
        ),
    )
    assert res_q1["state"] == "completed", res_q1
    assert question_calls["n"] == 1
    async with db.connection() as conn:
        failed_q = await one(
            conn,
            "select count(*) n from learn_questions where retired_reason='verification_failed'",
        )
        assert failed_q is not None and int(failed_q["n"]) == 1
        samples_remaining = await learn_content.question_samples(conn, 50)

    # Drain all remaining passages as failed so 0 eligible passages remain,
    # then verify the next run makes 0 calls.
    async with db.connection() as conn, transaction(conn):
        for s in samples_remaining:
            await learn_content.save_question_failure(conn, s, "failed verification")
    question_calls["n"] = 0
    res_q2 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=False,
            gaps=False,
            overview=False,
            quality=True,
            quality_questions=1,
            digest=False,
        ),
    )
    assert res_q2["state"] == "completed", res_q2
    assert question_calls["n"] == 0
    monkeypatch.setattr(learn_model, "complete", orig_complete)


async def test_item5_stable_source_version_range_references(db, monkeypatch):
    # 1) Create source v1 and generate quality question + guide.
    async with db.connection() as conn, transaction(conn):
        src = (
            await ingest.create(
                conn,
                SourceCreate(kind="file", title="Range Doc", media_type="text/markdown"),
                "Range stability evidence in Taipei 😀𠮷 with exact offsets.".encode(),
            )
        )["source"]["id"]
    await work(db)

    res1 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=False,
            gaps=False,
            overview=False,
            quality=True,
            quality_questions=1,
            digest=False,
        ),
    )
    assert res1["state"] == "completed", res1
    assert res1["report"]["quality"]["recall"] == 1.0

    async with db.connection() as conn:
        q_before = (await learn_content.questions(conn, 10))[0]
        old_chunk_id = q_before["chunk_id"]
        assert q_before["source_id"] == src
        assert q_before["version"] == 1
        assert q_before["retired_reason"] is None

    # 2) Reprocess source in place -> chunk ids are replaced, range & text stay identical.
    async with db.connection() as conn, transaction(conn):
        await ingest.reprocess(conn, src)
    await work(db)

    async with db.connection() as conn:
        new_chunk = await one(
            conn, "select id from chunks where source_id=:id and is_current=1", {"id": src}
        )
        assert new_chunk is not None
        assert new_chunk["id"] != old_chunk_id

    res2 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=False,
            gaps=False,
            overview=False,
            quality=True,
            quality_questions=1,
            digest=False,
        ),
    )
    assert res2["state"] == "completed", res2
    assert res2["report"]["quality"]["recall"] == 1.0
    assert res2["report"]["quality"]["mrr"] == 1.0

    async with db.connection() as conn:
        q_after = (await learn_content.questions(conn, 10))[0]
        assert q_after["id"] == q_before["id"]
        assert q_after["retired_reason"] is None
        q_runs = (await learn.listing(conn, "quality"))["items"]
        assert q_runs[0]["question_ids"] == q_runs[1]["question_ids"] == [q_before["id"]]

    # 3) Advance source to v2 and delete v1 chunks (simulating superseded version cleanup).
    async with db.connection() as conn, transaction(conn):
        b2 = await blobs.put(
            conn, "Version two updated range evidence in Tainan 😀𠮷.".encode(), "text/markdown"
        )
        await ingest.enqueue(conn, src, b2.sha256, "text/markdown", "update")
    await work(db)
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "delete from chunks where source_id=:id and version=1", {"id": src})
        # Asking guide_batch for superseded version 1 switches to current_version=2!
        batch_from_stale = await learn_content.guide_batch(conn, src, 1, 0)
        assert len(batch_from_stale) == 1
        assert batch_from_stale[0]["version"] == 2

    res3 = await run(
        db,
        Policy(
            language="en",
            watches=False,
            guides=True,
            gaps=False,
            overview=False,
            quality=True,
            quality_questions=1,
            digest=False,
        ),
    )
    assert res3["state"] == "completed", res3
    assert res3["report"]["guides"] == 1
    async with db.connection() as conn:
        superseded = await one(
            conn,
            "select retired_reason from learn_questions where id=:id",
            {"id": q_before["id"]},
        )
        assert superseded is not None and superseded["retired_reason"] == "superseded"
        active_v2 = await learn_content.questions(conn, 10)
        assert len(active_v2) == 1
        assert active_v2[0]["version"] == 2
        g_v2 = await learn_content.guide(conn, src)
        assert g_v2 is not None and g_v2["version"] == 2
        part_row = await one(
            conn,
            "select char_start,char_end from learn_guide_parts where source_id=:id and version=2",
            {"id": src},
        )
        assert part_row is not None
        assert part_row["char_start"] == 0 and part_row["char_end"] > 0


async def test_item6_gap_lifecycle_and_cancelled_acceptance_recovery(db, monkeypatch):
    question = "What is the KQ918 thermal conductivity value?"
    await ask(db, question)

    state = {"doc_text": "Completely unrelated cooking recipe for sourdough bread."}

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        if path in {"/unrelated", "/relevant", "/cancel-me"}:
            return 200, {"Content-Type": "text/plain"}, state["doc_text"].encode()
        return 404, {}, b""

    async with http_peer(handler) as base:
        # 1) Search finds a candidate; accepting an unrelated source returns gap to 'open',
        # not stuck in 'candidates'.
        monkeypatch.setenv(
            "GLM_LEARN_FAKE_RESULTS",
            json.dumps(
                [
                    {
                        "url": base + "/unrelated",
                        "title": "Unrelated candidate",
                        "snippet": "Unrelated",
                    },
                    {
                        "url": base + "/cancel-me",
                        "title": "Candidate whose job is cancelled",
                        "snippet": "Cancel test",
                    },
                ]
            ),
        )
        res1 = await run(
            db, Policy(language="en", watches=False, guides=False, overview=False, quality=False)
        )
        assert res1["state"] == "completed", res1
        async with db.connection() as conn:
            gap = (await learn.listing(conn, "gaps"))["items"][0]
            assert gap["state"] == "candidates"
            assert gap["search_attempts"] == 1
            inbox = (await learn.listing(conn, "inbox"))["items"]
            unrelated_cand = next(x for x in inbox if x["url"].endswith("/unrelated"))
            cancel_cand = next(x for x in inbox if x["url"].endswith("/cancel-me"))

        # Test cancelled acceptance job recovery: accept, cancel the job before worker runs,
        # and verify it returns to 'new'.
        async with db.connection() as conn, transaction(conn):
            accepted_row = await learn.accept(conn, cancel_cand["id"])
            assert accepted_row["state"] == "accepted"
            assert accepted_row["job_id"] is not None
            await jobs.cancel(conn, accepted_row["job_id"])
        async with db.connection() as conn, transaction(conn):
            recovered = (await learn.listing(conn, "inbox", state="new"))["items"]
            rec_item = next(x for x in recovered if x["id"] == cancel_cand["id"])
            assert rec_item["state"] == "new"
            assert rec_item["last_error"] is not None
            # Now it can be rejected cleanly!
            rejected = await learn.reject(conn, cancel_cand["id"])
            assert rejected["state"] == "rejected"

        # Accept the unrelated candidate and run learning: resolve sees 0 hits on the
        # unrelated source, so the gap returns from 'candidates' to 'open' with
        # search_attempts preserved!
        async with db.connection() as conn, transaction(conn):
            await learn.accept(conn, unrelated_cand["id"])
        await work(db)
        res2 = await run(
            db,
            Policy(
                language="en",
                watches=False,
                guides=False,
                gaps=True,
                overview=False,
                quality=False,
            ),
        )
        assert res2["state"] == "completed", res2
        async with db.connection() as conn:
            gap_after_unrelated = await learn.get(conn, "gaps", gap["id"])
            assert gap_after_unrelated["state"] == "open"
            assert gap_after_unrelated["search_attempts"] == 1

        # 2) Now provide a relevant source for the gap: resolve moves gap to 'source_added'
        # and digest says "ask again" (not "now provides evidence").
        state["doc_text"] = "KQ918 thermal conductivity value is 42 W/mK."
        monkeypatch.setenv(
            "GLM_LEARN_FAKE_RESULTS",
            json.dumps(
                [
                    {
                        "url": base + "/relevant",
                        "title": "KQ918 specification sheet",
                        "snippet": "KQ918 thermal conductivity",
                    }
                ]
            ),
        )
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn, "update knowledge_gaps set searched_at=systimestamp-interval '5' day"
            )
        await run(
            db, Policy(language="en", watches=False, guides=False, overview=False, quality=False)
        )
        async with db.connection() as conn, transaction(conn):
            inbox2 = (await learn.listing(conn, "inbox", state="new"))["items"]
            rel_cand = next(x for x in inbox2 if x["url"].endswith("/relevant"))
            await learn.accept(conn, rel_cand["id"])
        await work(db)

        res3 = await run(
            db,
            Policy(
                language="en",
                watches=False,
                guides=False,
                gaps=True,
                overview=False,
                quality=False,
            ),
        )
        assert len(res3["report"]["resolved"]) == 1
        async with db.connection() as conn:
            gap_added = await learn.get(conn, "gaps", gap["id"])
            assert gap_added["state"] == "source_added"
            assert gap_added["search_attempts"] == 2
            digest_text = (await ingestion.version(conn, res3["digest_source_id"]))["text_content"]
            assert "Added [a source]" in digest_text
            assert "ask again" in digest_text
            assert "now provides evidence" not in digest_text

        # 3) If nothing answers it after 7 days, it returns to 'open'
        # with search_attempts preserved.
        async with db.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update knowledge_gaps set source_added_at=systimestamp-interval '8' day "
                "where id=:id",
                {"id": gap["id"]},
            )
            await learn_content.sync_gaps(conn)
            gap_reopened = await learn.get(conn, "gaps", gap["id"])
            assert gap_reopened["state"] == "open"
            assert gap_reopened["search_attempts"] == 2

        # 4) When a grounded answer to the question is produced, the gap transitions to 'answered'.
        async with db.connection() as conn:
            rel_source_id = (await learn.get(conn, "inbox", rel_cand["id"]))["source_id"]
        ans = await ask(db, question, source_ids=[rel_source_id])
        assert ans.assistant_message.evidence == "grounded"
        res4 = await run(
            db,
            Policy(
                language="en",
                watches=False,
                guides=False,
                gaps=True,
                overview=False,
                quality=False,
                digest=False,
            ),
        )
        assert res4["report"].get("gaps_answered") == 1
        async with db.connection() as conn:
            gap_answered = await learn.get(conn, "gaps", gap["id"])
            assert gap_answered["state"] == "answered"


async def test_item7_sitemap_prefix_lastmod_cursor_bad_links_and_entry_id(db, monkeypatch):
    state = {"rss_url_suffix": "/news/v1"}

    def handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        if path == "/sitemap.xml":
            # 50 non-matching /blog/ entries first, then 4 matching /docs/ entries with
            # out-of-order <lastmod>, plus 1 malformed javascript: URL.
            blog_entries = "".join(
                f"<url><loc>{state['base']}/blog/post-{i}</loc>"
                f"<lastmod>2026-04-{i % 28 + 1:02d}</lastmod></url>"
                for i in range(1, 51)
            )
            docs_entries = (
                f"<url><loc>{state['base']}/docs/page-1</loc><lastmod>2026-01-01</lastmod></url>"
                f"<url><loc>{state['base']}/docs/page-2</loc><lastmod>2026-03-01</lastmod></url>"
                f"<url><loc>{state['base']}/docs/page-3</loc><lastmod>2026-02-01</lastmod></url>"
                f"<url><loc>{state['base']}/docs/page-4</loc></url>"
                "<url><loc>javascript:void(0)</loc><lastmod>2026-05-01</lastmod></url>"
            )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"{blog_entries}{docs_entries}</urlset>"
            )
            return 200, {"Content-Type": "application/xml"}, xml.encode()
        if path == "/feed.xml":
            rss = f"""<?xml version="1.0"?>
            <rss version="2.0"><channel><title>Feed</title>
              <item>
                <guid>bad-guid</guid>
                <title>Mail link</title>
                <link>mailto:editor@example.com</link>
              </item>
              <item>
                <guid>entry-guid-1</guid>
                <title>Urban heat report</title>
                <link>{state["base"]}{state["rss_url_suffix"]}</link>
                <description>Taipei shade and wind study 😀𠮷</description>
              </item>
            </channel></rss>"""
            return 200, {"Content-Type": "application/rss+xml"}, rss.encode()
        if path.startswith("/docs/") or path.startswith("/news/"):
            return (
                200,
                {"Content-Type": "text/plain"},
                f"Document content for {path} with Taipei shade data 😀𠮷.".encode(),
            )
        if path.startswith("/search"):
            payload = {
                "results": [
                    {"url": "javascript:alert(1)", "title": "Bad result", "content": "skip me"},
                    {
                        "url": state["base"] + "/docs/search-result-1",
                        "title": "Valid search result",
                        "content": "keep me",
                    },
                ]
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()
        return 404, {}, b""

    async with http_peer(handler) as base:
        state["base"] = base
        # Seed notebook with a source so relevance threshold 0.0 passes cleanly.
        async with db.connection() as conn, transaction(conn):
            await ingest.create(
                conn,
                SourceCreate(kind="file", title="Seed", media_type="text/markdown"),
                b"Taipei shade and wind study.",
            )
        await work(db)

        # 1) Sitemap watch with url_prefix=/docs/ and Policy(max_items=2):
        # First run filters /docs/ before slicing, orders by <lastmod> desc (page-2, page-3),
        # skips javascript:void(0), and advances cursor_state.offset to 2.
        async with db.connection() as conn, transaction(conn):
            sm_watch = await learn.add_watch(
                conn,
                WatchInput(
                    kind="sitemap",
                    title="Docs Sitemap",
                    target=base + "/sitemap.xml",
                    url_prefix=base + "/docs/",
                    relevance_threshold=0.0,
                ),
            )
        res_sm1 = await run(
            db,
            Policy(
                language="en",
                max_items=2,
                guides=False,
                overview=False,
                quality=False,
                gaps=False,
                digest=False,
            ),
            watch_id=sm_watch["id"],
        )
        assert res_sm1["state"] == "completed", res_sm1
        sm_rep1 = res_sm1["report"]
        assert sm_rep1["candidates"] == 2
        assert sm_rep1["skipped_entries"] == 1
        async with db.connection() as conn:
            w_after1 = await learn.get(conn, "watches", sm_watch["id"])
            assert w_after1["cursor_state"]["offset"] == 2
            inbox1 = (await learn.listing(conn, "inbox"))["items"]
            urls1 = [x["url"] for x in inbox1]
            assert base + "/docs/page-2" in urls1
            assert base + "/docs/page-3" in urls1
            assert base + "/docs/page-1" not in urls1

        # Second run starts at offset=2, discovers page-1 and page-4, and wraps offset to 0.
        res_sm2 = await run(
            db,
            Policy(
                language="en",
                max_items=2,
                guides=False,
                overview=False,
                quality=False,
                gaps=False,
                digest=False,
            ),
            watch_id=sm_watch["id"],
        )
        assert res_sm2["state"] == "completed", res_sm2
        sm_rep2 = res_sm2["report"]
        assert sm_rep2["candidates"] == 2
        async with db.connection() as conn:
            w_after2 = await learn.get(conn, "watches", sm_watch["id"])
            assert w_after2["cursor_state"]["offset"] == 0
            inbox2 = (await learn.listing(conn, "inbox"))["items"]
            urls2 = [x["url"] for x in inbox2]
            assert base + "/docs/page-1" in urls2
            assert base + "/docs/page-4" in urls2

        # 2) RSS feed watch skips mailto: link and deduplicates by (watch_id, entry_id)
        # when the entry URL changes from /news/v1 to /news/v2.
        async with db.connection() as conn, transaction(conn):
            rss_watch = await learn.add_watch(
                conn,
                WatchInput(
                    kind="feed",
                    title="News Feed",
                    target=base + "/feed.xml",
                    relevance_threshold=0.0,
                ),
            )
        res_rss1 = await run(
            db,
            Policy(
                language="en",
                guides=False,
                overview=False,
                quality=False,
                gaps=False,
                digest=False,
            ),
            watch_id=rss_watch["id"],
        )
        rss_rep1 = res_rss1["report"]
        assert rss_rep1["candidates"] == 1
        assert rss_rep1["skipped_entries"] == 1

        # Change entry URL to /news/v2 while keeping <guid>entry-guid-1</guid>.
        state["rss_url_suffix"] = "/news/v2"
        res_rss2 = await run(
            db,
            Policy(
                language="en",
                guides=False,
                overview=False,
                quality=False,
                gaps=False,
                digest=False,
            ),
            watch_id=rss_watch["id"],
        )
        rss_rep2 = res_rss2["report"]
        assert rss_rep2["candidates"] == 0

        # 3) SearXNGProvider skips bad result URL and keeps valid result.
        monkeypatch.setenv("GLM_LEARN_SEARCH_PROVIDER", "searxng")
        monkeypatch.setenv("GLM_SEARXNG_URL", base)
        async with db.connection() as conn, transaction(conn):
            q_watch = await learn.add_watch(
                conn,
                WatchInput(
                    kind="query",
                    title="Taipei Query",
                    target="Taipei shade",
                    relevance_threshold=0.0,
                ),
            )
        res_q = await run(
            db,
            Policy(
                language="en",
                guides=False,
                overview=False,
                quality=False,
                gaps=False,
                digest=False,
            ),
            watch_id=q_watch["id"],
        )
        assert res_q["state"] == "completed", res_q
        assert res_q["report"]["candidates"] == 1
        assert res_q["report"]["skipped_entries"] == 1
        async with db.connection() as conn:
            inbox_q = (await learn.listing(conn, "inbox"))["items"]
            assert any(x["url"] == base + "/docs/search-result-1" for x in inbox_q)


@pytest.mark.onnx
async def test_item8_onnx_relevance_score_calibration(raw_db):
    from glm.db import lifecycle, models
    from glm.embed import OracleOnnxEmbedder, for_notebook

    path = await models.fetch(raw_db.registry.settings)
    assert path.is_file()
    await lifecycle.initialize(raw_db.registry, raw_db.slug, "Calibration", "oracle_onnx")
    embedder = await for_notebook(raw_db.registry, raw_db.slug)
    assert isinstance(embedder, OracleOnnxEmbedder)

    passages = {
        "zh": (
            "臺北市推動綠色走廊與騎樓遮蔭計畫，透過行道樹冠層與通風廊道降低夏季都市熱島效應，"
            "並改善行人微氣候熱舒適度。"
        ),
        "en": (
            "Taipei urban heat island mitigation relies on continuous tree-lined corridors, "
            "shaded arcades, and wind ventilation paths to lower summer street temperatures."
        ),
    }
    candidates = {
        # Related
        "related_zh": "臺北都市熱島降溫策略：行道樹遮蔭與通風廊道實測分析",
        "related_en": (
            "Measuring street shade and wind corridors for Taipei urban heat island cooling"
        ),
        # Loosely related (general urban/building topic, not heat island shade corridors)
        "loose_zh": "城市公共自行車租借站點配置與捷運轉乘通勤量統計報告",
        "loose_en": "Municipal metro ridership statistics and public bicycle station placement",
        # Unrelated (cooking / astronomy)
        "unrelated_zh": "傳統酸種麵包發酵溫度控制與高筋麵粉水合比例食譜",
        "unrelated_en": "Sourdough bread fermentation schedule and flour hydration recipe",
    }

    doc_vecs = dict(
        zip(
            passages.keys(),
            await embedder.embed_documents(list(passages.values())),
            strict=True,
        )
    )
    query_vecs = {k: await embedder.embed_query(v) for k, v in candidates.items()}

    def cosine(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b, strict=True))

    scores = {
        "zh_zh": {
            "related": cosine(doc_vecs["zh"], query_vecs["related_zh"]),
            "loosely_related": cosine(doc_vecs["zh"], query_vecs["loose_zh"]),
            "unrelated": cosine(doc_vecs["zh"], query_vecs["unrelated_zh"]),
        },
        "en_en": {
            "related": cosine(doc_vecs["en"], query_vecs["related_en"]),
            "loosely_related": cosine(doc_vecs["en"], query_vecs["loose_en"]),
            "unrelated": cosine(doc_vecs["en"], query_vecs["unrelated_en"]),
        },
        "zh_en": {
            "related": cosine(doc_vecs["zh"], query_vecs["related_en"]),
            "loosely_related": cosine(doc_vecs["zh"], query_vecs["loose_en"]),
            "unrelated": cosine(doc_vecs["zh"], query_vecs["unrelated_en"]),
        },
        "en_zh": {
            "related": cosine(doc_vecs["en"], query_vecs["related_zh"]),
            "loosely_related": cosine(doc_vecs["en"], query_vecs["loose_zh"]),
            "unrelated": cosine(doc_vecs["en"], query_vecs["unrelated_zh"]),
        },
    }
    print("ONNX_SCORES=" + json.dumps(scores, indent=2))
    for pair_scores in scores.values():
        assert pair_scores["related"] > pair_scores["loosely_related"] > pair_scores["unrelated"]
        # With multilingual-e5-small, even unrelated texts score well above 0.65:
        assert pair_scores["unrelated"] > 0.65


async def test_item8_smaller_defects(db, monkeypatch):
    import time

    import httpx
    from pydantic import SecretStr

    import glm.jobs.handlers.ingest as ingest_handler
    from glm.api.app import create_app
    from glm.dto import TokenCreate
    from glm.learn.digest import markdown_text, render
    from glm.store import tokens

    # 1) Default WatchInput relevance_threshold is calibrated to 0.84.
    assert WatchInput(kind="sources").relevance_threshold == 0.84

    # 2) Outside addresses are literal code spans, not GFM-autolinkable escaped text.
    # web/tests/learn-digest.test.tsx verifies anchors and visible text in the real renderer.
    escaped = markdown_text("Visit https://evil.example/phish and www.evil.example [click](x)")
    assert "` https://evil.example/phish `" in escaped
    assert "` www.evil.example `" in escaped
    assert r"\[click\]\(x\)" in escaped

    # 3) Digest forecast > 365 days says "more than a year" / "超過一年",
    # and Chinese digest uses Chinese punctuation without ASCII ';' or '.'.
    _, zh_digest = render(
        "zh-Hant",
        "2026-11-10",
        {
            "storage": {
                "bytes": 17 * 1024**2,
                "headroom_bytes": 20 * 1024**3 - 17 * 1024**2,
                "forecast_days": 46771.3,
            },
            "budget": "model_tokens",
        },
        [],
        2,
        1,
        "test",
    )
    assert "儲存空間：0.017 / 20 GB；剩餘 19.983 GB。" in zh_digest
    assert "20 GB;" not in zh_digest
    assert "GB." not in zh_digest
    assert "依近期配置量推估剩餘天數：超過一年。" in zh_digest
    assert "46771.3" not in zh_digest

    _, en_digest = render(
        "en",
        "2026-11-10",
        {
            "storage": {
                "bytes": 17 * 1024**2,
                "headroom_bytes": 20 * 1024**3 - 17 * 1024**2,
                "forecast_days": 46771.3,
            }
        },
        [],
        2,
        1,
        "test",
    )
    assert "Days remaining at recent allocation growth: more than a year." in en_digest

    # 4) Updated source description in changes() describes the first new/changed passage
    # compared with the previous version, not the unchanged first sentence.
    async with db.connection() as conn, transaction(conn):
        s_upd = (
            await ingest.create(
                conn,
                SourceCreate(
                    kind="file",
                    title="Report https://evil.example/link",
                    media_type="text/markdown",
                ),
                b"Unchanged opening sentence in version one.\n\nOld version one body paragraph.",
            )
        )["source"]["id"]
    await work(db)
    res_v1 = await run(
        db,
        Policy(
            language="en", watches=False, guides=False, gaps=False, overview=False, quality=False
        ),
        force_digest=True,
    )
    assert res_v1["state"] == "completed"

    v2_text = (
        "Unchanged opening sentence in version one.\n\n"
        "Brand new second paragraph in version two 😀𠮷."
    )
    async with db.connection() as conn, transaction(conn):
        b2 = await blobs.put(conn, v2_text.encode(), "text/markdown")
        await ingest.enqueue(conn, s_upd, b2.sha256, "text/markdown", "update")
    await work(db)

    res_v2 = await run(
        db,
        Policy(
            language="en", watches=False, guides=False, gaps=False, overview=False, quality=False
        ),
        force_digest=True,
    )
    assert res_v2["state"] == "completed"
    async with db.connection() as conn:
        chg = await learn_content.changes(conn, res_v2["id"], 10)
        upd_item = next(x for x in chg if x["id"] == s_upd)
        assert upd_item["version"] == 2
        assert upd_item["quote"] == "Brand new second paragraph in version two 😀𠮷."
        assert v2_text[upd_item["char_start"] : upd_item["char_end"]] == upd_item["quote"]
        digest_v2 = (await ingestion.version(conn, res_v2["digest_source_id"]))["text_content"]
        assert markdown_text(upd_item["quote"]) in digest_v2
        assert "` https://evil.example/link `" in digest_v2

    # 5) Watch query-string values are shown to the owner and redacted for a read-only token.
    async with db.connection() as conn, transaction(conn):
        await learn.add_watch(
            conn,
            WatchInput(
                kind="feed",
                title="Keyed Feed",
                target="https://example.org/feed.xml?api_key=supersecret123&format=rss",
                url_prefix="https://example.org/items?token=prefixsecret456",
            ),
        )
        read_tok = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))

    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("owner-secret")
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_owner = await client.get(
                "/api/v1/notebooks/test/watches",
                headers={"Authorization": "Bearer owner-secret"},
            )
            assert r_owner.status_code == 200
            w_owner = next(
                x for x in r_owner.json()["items"] if x["config"]["title"] == "Keyed Feed"
            )
            assert "supersecret123" in w_owner["config"]["target"]
            assert "prefixsecret456" in w_owner["config"]["url_prefix"]

            r_read = await client.get(
                "/api/v1/notebooks/test/watches",
                headers={"Authorization": f"Bearer {read_tok.token}"},
            )
            assert r_read.status_code == 200
            w_read = next(x for x in r_read.json()["items"] if x["config"]["title"] == "Keyed Feed")
            assert "supersecret123" not in w_read["config"]["target"]
            assert "api_key=<redacted>" in w_read["config"]["target"]
            assert "prefixsecret456" not in w_read["config"]["url_prefix"]
            assert "token=<redacted>" in w_read["config"]["url_prefix"]
    finally:
        await app.state.token_usage.close()
        db.registry.settings.auth_disabled = True

    # 6) Candidate extraction enforces extract_timeout.
    def slow_handler(path: str, body: bytes, headers: dict[str, str]):
        if path == "/robots.txt":
            return 404, {}, b""
        return 200, {"Content-Type": "text/plain"}, b"Slow candidate body"

    async with http_peer(slow_handler) as base:
        async with db.connection() as conn, transaction(conn):
            cand = await learn.candidate(
                conn,
                url=base + "/slow-extract",
                title="Slow extract",
                snippet="slow",
                origin="watch",
                reason="watch_url",
                relevance=0.9,
            )
            assert cand is not None
            await learn.accept(conn, cand["id"])

        orig_extract = ingest_handler.extract

        def blocking_extract(data: bytes, url: str, media_type: str | None, **kwargs):
            time.sleep(2.5)
            return orig_extract(data, url, media_type, **kwargs)

        monkeypatch.setenv("GLM_EXTRACT_TIMEOUT", "1")
        monkeypatch.setattr(ingest_handler, "extract", blocking_extract)
        await work(db, fail=False)
        monkeypatch.setattr(ingest_handler, "extract", orig_extract)

        async with db.connection() as conn, transaction(conn):
            await learn.sync_inbox(conn)
            after_cand = await learn.get(conn, "inbox", cand["id"])
            assert after_cand["state"] == "new"
            assert after_cand["last_error"] is not None


async def test_c15_unmeasured_quality_run_saves_no_number_and_reports_why(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = Policy(
        language="en",
        watches=False,
        guides=False,
        gaps=False,
        overview=False,
        quality=True,
        quality_questions=1,
        digest=True,
    )
    res_empty = await run(db, policy, force_digest=True)
    assert res_empty["state"] == "completed", res_empty
    q_empty = res_empty["report"]["quality"]
    assert q_empty.get("measured") is False
    assert "no eligible passages" in str(q_empty.get("reason", ""))
    for numeric_key in ("sample_size", "recall", "mrr", "alert"):
        assert numeric_key not in q_empty
    async with db.connection() as conn:
        assert (await learn.listing(conn, "quality"))["items"] == []
        digest_text = (await ingestion.version(conn, res_empty["digest_source_id"]))["text_content"]
        assert "Retrieval quality was not measured" in digest_text
        assert "no eligible passages" in digest_text
        assert "Recall@" not in digest_text

    await seed(
        db.registry,
        db.slug,
        [("One", "Original passage about Taipei urban cooling corridors.")],
    )
    orig_complete = learn_model.complete

    async def unverified_complete(model, system, turns, options):
        payload = json.loads(turns[0].content)
        if payload.get("task") == "question":
            return '{"question": "What is discussed?", "answer": "nonexistent substring"}'
        return await orig_complete(model, system, turns, options)

    monkeypatch.setattr(learn_model, "complete", unverified_complete)
    res_unverified = await run(db, policy, force_digest=False)
    assert res_unverified["state"] == "completed", res_unverified
    q_unverified = res_unverified["report"]["quality"]
    assert q_unverified.get("measured") is False
    assert "no verified questions" in str(q_unverified.get("reason", ""))
    for numeric_key in ("sample_size", "recall", "mrr", "alert"):
        assert numeric_key not in q_unverified
    async with db.connection() as conn:
        assert (await learn.listing(conn, "quality"))["items"] == []
