"""Take-over integration contracts against disposable Oracle notebooks."""
# ruff: noqa: F811

import json
from pathlib import Path

import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox
from test_channels import channel_env, paired, settle  # noqa: F401
from test_studio import generate, studio_db  # noqa: F401

from glm.db.sql import transaction
from glm.jobs.context import JobContext
from glm.llm.base import Delta, Final, Usage
from glm.store import jobs, studio
from glm.studio.fake import StudioFake
from glm.studio.service import Generation
from glm.studio.types import Create, Parameters


async def test_unverified_audio_remains_readable_but_is_never_synthesized(
    studio_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from glm.studio import render
    from glm.studio.speech import FakeSpeech

    spoken: list[str] = []
    original_speak = FakeSpeech.speak

    async def capture(self, text, voice, language):
        spoken.append(text)
        return await original_speak(self, text, voice, language)

    monkeypatch.setattr(FakeSpeech, "speak", capture)
    async with studio_db.connection() as conn, transaction(conn):
        artifact = await studio.create(
            conn,
            Create(kind="audio_overview", parameters=Parameters(speech_profile="tones")),
            "test",
        )
        job = await jobs.claim(conn, "audio-review", 120)
        assert job is not None
    runner = Generation(JobContext(studio_db.registry, studio_db.slug, job), artifact, {})
    sections = [
        {
            "id": "chapter",
            "title": "查核",
            "units": [
                {"text": "Supported observation.", "speaker": 1, "refs": [1]},
                {
                    "text": "未證實營收成長35%。",
                    "speaker": 2,
                    "refs": [],
                    "unverified": True,
                    "unverified_reason": "quote missing",
                },
            ],
        }
    ]
    result = await runner.audio(sections)
    assert all("35" not in value for value in spoken)
    omitted = [t for t in result["transcript"] if t.get("unverified")]
    assert len(omitted) == 1 and omitted[0]["unverified_reason"] == "quote missing"
    assert omitted[0]["start"] == omitted[0]["end"]
    artifact["content"] = {"sections": sections, "audio": result}
    assert "Unverified" in render.markdown(artifact, slug=studio_db.slug)


async def test_five_chapters_each_continue_inside_admitted_budget(
    studio_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from contextvars import ContextVar

    from glm.studio.registry import kinds
    from glm.studio.service import _compute_plan_estimate, studio_tokens

    original_evidence = studio.evidence
    paragraph = "The observatory measures stellar brightness and documents calibration. " * 50

    async def large_evidence(conn, params, token_limit=None):
        original = (await original_evidence(conn, params, token_limit))[0]
        return [
            {
                **original,
                "quote": paragraph,
                "char_start": i * len(paragraph),
                "char_end": (i + 1) * len(paragraph),
            }
            for i in range(90)
        ]

    monkeypatch.setattr(studio, "evidence", large_evidence)
    counts: dict[str, int] = {}
    observed: list[int] = []
    held = ContextVar("studio_test_held_sessions", default=0)
    original_connection = JobContext.connection

    @asynccontextmanager
    async def tracked_connection(ctx):
        async with original_connection(ctx) as conn:
            token = held.set(held.get() + 1)
            try:
                yield conn
            finally:
                held.reset(token)

    monkeypatch.setattr(JobContext, "connection", tracked_connection)

    async def continue_each_chapter(self, system, turns, options):
        payload = json.loads(turns[-1].content)
        observed.append(studio_tokens(system + turns[-1].content) + options.max_output_tokens)
        assert held.get() == 0
        marker = payload["evidence"][0]["marker"]
        quote = "The observatory measures stellar brightness"
        if payload["view"] != "audio":
            units = [
                {
                    "text": f"Observatory topic {suffix}",
                    "refs": [marker],
                    "quotes": [{"marker": marker, "quote": quote}],
                }
                for suffix in "ABCDE"
            ]
            reason = "end_turn"
        else:
            chapter = str(payload["context_data"]["chapter_number"])
            counts[chapter] = counts.get(chapter, 0) + 1
            suffix = "ABCD"[counts[chapter] - 1]
            units = [
                {
                    "text": f"Stellar brightness observation {suffix}.",
                    "speaker": speaker,
                    "refs": [marker],
                    "quotes": [{"marker": marker, "quote": quote}],
                }
                for speaker in (1, 2)
            ]
            reason = "end_turn" if counts[chapter] == 4 else "max_tokens"
        raw = json.dumps({"units": units})
        yield Delta(raw)
        yield Final(raw, reason, Usage(input_tokens=10, output_tokens=10))

    monkeypatch.setattr(StudioFake, "stream", continue_each_chapter)
    artifact = await generate(studio_db, "audio_overview")
    assert list(counts.values()) == [4] * 5
    assert len(observed) == 21
    assert sum(observed) == artifact["accounting"]["budget_tokens"] <= 600000
    assert all(len(s["units"]) == 8 for s in artifact["content"]["sections"])
    plan = _compute_plan_estimate(
        source_tokens=100000,
        passage_count=100,
        kind=kinds()["audio_overview"],
        params=Parameters(),
        language="en",
        context_tokens=120000,
        output_tokens=8192,
        total_tokens=600000,
        model_name="fake",
        reducer_name="fake",
    )
    assert len(observed) <= plan["estimated_calls"]


def test_notice_keeps_warning_when_many_references_fill_the_line() -> None:
    from glm.studio.render import notification_body

    for language, warning in (("en", "Unverified"), ("zh-Hant", "未驗證")):
        body = notification_body(
            {
                "language": language,
                "content": {
                    "sections": [
                        {
                            "units": [
                                {
                                    "text": "Observation " * 50,
                                    "refs": list(range(1, 101)),
                                    "unverified": True,
                                    "unverified_reason": "missing quote",
                                }
                            ]
                        }
                    ]
                },
            },
            kind_label="Briefing",
            source_count=1,
        )
        summary = body.splitlines()[-1]
        assert len(summary) <= 200 and warning in summary


async def test_blob_cleanup_discovers_owners_and_batches_deletion(studio_db: Sandbox) -> None:
    from glm.db.sql import execute, one
    from glm.store import blobs

    async with studio_db.connection() as conn, transaction(conn):
        owned = await blobs.put(conn, b"future-feature-content", "text/plain")
        await execute(conn, "create table studio_review_owner (resource_sha256 char(64))")
        await execute(conn, "insert into studio_review_owner values (:sha)", {"sha": owned.sha256})
        hashes = [
            (await blobs.put(conn, f"orphan-{i}".encode(), "text/plain")).sha256 for i in range(21)
        ]
        await studio.sweep_orphan_blobs(conn)
        assert await one(conn, "select sha256 from blobs where sha256=:sha", {"sha": owned.sha256})
        left = await one(
            conn,
            "select count(*) n from blobs where sha256 in (select sha from "
            "json_table(:hashes, '$[*]' columns (sha varchar2(64) path '$')))",
            {"hashes": json.dumps(hashes)},
        )
        assert left and left["n"] == 0


async def test_audio_archive_round_trip_omits_feed_capability(
    studio_db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
) -> None:
    import httpx

    from glm.api.app import create_app
    from glm.archive.export import export_file
    from glm.archive.restore import restore_file, verify_file
    from glm.store import blobs

    artifact = await generate(studio_db, "audio_overview", speech_profile="tones")
    async with studio_db.connection() as conn, transaction(conn):
        await studio.feed_secret(conn, create_if_missing=True)
        part = await studio.audio_part(conn, artifact["id"])
        assert part is not None
        audio_bytes = b"".join([chunk async for chunk in blobs.stream(conn, part["sha256"])])
    path = tmp_path / "studio.glma"
    await export_file(
        studio_db.registry, studio_db.slug, path, settings=FAST, without_credentials=True
    )
    manifest = verify_file(path)
    feed_table = next(t for t in manifest["tables"] if t["name"] == "STUDIO_FEED")
    assert feed_table.get("omitted") == "credential material"
    result = await restore_file(studio_db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]
    app = create_app(registry=studio_db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        base = f"/api/v1/notebooks/{target.slug}/artifacts/{artifact['id']}"
        detail = await client.get(base)
        assert detail.status_code == 200 and detail.json()["provenance"] == "derived"
        assert detail.json()["citations"] == artifact["citations"]
        response = await client.get(base + "/audio")
        assert response.status_code == 200 and response.content == audio_bytes
    await app.state.token_usage.close()
    async with target.connection() as conn:
        assert await studio.feed_secret(conn) is None
    print("Studio archive: audio bytes, citations and artifact restored; private feed omitted")


async def test_nested_map_continuation_keeps_growing_one_root(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads: list[dict] = []

    async def branches(self, system, turns, options):
        payload = json.loads(turns[-1].content)
        payloads.append(payload)
        evidence = payload["evidence"][0]
        support = {
            "refs": [evidence["marker"]],
            "quotes": [{"marker": evidence["marker"], "quote": evidence["text"][:30]}],
        }
        raw = json.dumps(
            {
                "units": [
                    {
                        "text": "Observation",
                        **support,
                        "children": [{"text": f"Branch {'ABC'[len(payloads) - 1]}", **support}],
                    }
                ]
            }
        )
        yield Delta(raw)
        yield Final(raw, "end_turn" if len(payloads) == 3 else "max_tokens", Usage())

    monkeypatch.setattr(StudioFake, "stream", branches)
    artifact = await generate(studio_db, "mind_map")
    root = artifact["content"]["sections"][0]["units"][0]
    assert [c["text"] for c in root["children"]] == ["Branch A", "Branch B", "Branch C"]
    assert len(payloads[2]["context_data"]["accepted_units"][0]["children"]) == 2


async def test_reducer_call_rejects_evidence_that_only_fits_the_writer(studio_db: Sandbox) -> None:
    from glm.studio.registry import kinds

    async with studio_db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="briefing"), "test")
        job = await jobs.claim(conn, "reducer-review", 120)
        assert job is not None
    runner = Generation(JobContext(studio_db.registry, studio_db.slug, job), artifact, {})
    runner.context_tokens = 120000
    runner.reducer_context_tokens = 4000
    runner.reducer_output_tokens = 500
    runner.model = StudioFake()
    runner.reducer_model = StudioFake()
    runner.allowed = {1}
    with pytest.raises(ValueError, match="context budget"):
        await runner.generate(
            "map:0:0",
            [{"marker": 1, "text": "observations " * 3000}],
            kinds()["briefing"],
            "Summarize the observations.",
            model=runner.reducer_model,
        )
    assert not any(key.startswith("call:") for key in runner.steps)


async def test_cancellation_joins_audio_assembler_before_removing_inputs(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from glm.studio import audio

    entered = threading.Event()
    release = threading.Event()
    inputs_exist: list[bool] = []
    original = audio.assemble

    def blocked(segments, ffmpeg, spool):
        entered.set()
        assert release.wait(10)
        inputs_exist.append(all(path.exists() for path, _ in segments))
        return original(segments, ffmpeg, spool)

    monkeypatch.setattr(audio, "assemble", blocked)
    async with studio_db.connection() as conn, transaction(conn):
        artifact = await studio.create(
            conn,
            Create(kind="audio_overview", parameters=Parameters(speech_profile="tones")),
            "test",
        )
        job = await jobs.claim(conn, "audio-cancel-review", 120)
        assert job is not None
    runner = Generation(JobContext(studio_db.registry, studio_db.slug, job), artifact, {})
    task = asyncio.create_task(
        runner.audio(
            [
                {
                    "id": "intro",
                    "title": "Intro",
                    "units": [{"text": "A grounded observation.", "refs": [1], "speaker": 1}],
                }
            ]
        )
    )
    try:
        async with asyncio.timeout(10):
            while not entered.is_set():  # noqa: ASYNC110 - thread-owned barrier
                await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.05)
        settled_early = task.done()
    finally:
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # Joining the default executor prevents this test itself abandoning a thread.
        async with asyncio.timeout(10):
            while not inputs_exist:  # noqa: ASYNC110 - thread-owned result
                await asyncio.sleep(0.01)
    assert not settled_early and inputs_exist == [True]


async def test_studio_notices_reach_local_channel_in_both_languages_without_replacing_digest(
    studio_db: Sandbox, channel_env
) -> None:
    from glm.channels.service import runtime
    from glm.channels.types import Inbound
    from glm.store import channels

    await paired(studio_db)
    service = runtime(studio_db.registry)
    try:
        async with studio_db.connection() as conn, transaction(conn):
            await jobs.enqueue(
                conn,
                "channel.notify",
                {
                    "target": "all",
                    "kind": "digest",
                    "title": "Learning digest",
                    "body_markdown": "Independent learning digest remains here.",
                },
            )
        await settle(studio_db)
        for language in ("en", "zh-Hant"):
            channel_env.messages.clear()
            async with studio_db.connection() as conn, transaction(conn):
                artifact = await studio.create(
                    conn,
                    Create(
                        kind="briefing",
                        language=language,
                        title=f"Studio {language}",
                        parameters=Parameters(notify=True),
                    ),
                    "test",
                )
            await settle(studio_db)
            async with studio_db.connection() as conn:
                assert (await studio.get(conn, artifact["id"]))["state"] == "ready"
                digest = await channels.latest_digest(conn)
                assert digest is not None and digest["title"] == "Learning digest"
            messages = [m["text"] for m in channel_env.messages if m["method"] == "sendMessage"]
            assert any(f"Studio {language}" in m for m in messages)
            print(f"LOCAL NOTICE {language}: " + "\n".join(messages))
        channel_env.messages.clear()
        await service.receive("tg", Inbound(id="studio-review-digest", chat="123", text="/digest"))
        await settle(studio_db)
        response = "\n".join(m.get("text", "") for m in channel_env.messages)
        assert "Independent learning digest remains here" in response and "Studio" not in response
        print("LOCAL /digest: " + response)
    finally:
        await service.close()


async def test_real_disconnect_during_oracle_slice_counts_reconnects(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import socket

    import httpx
    import uvicorn

    from glm.api.app import create_app
    from glm.db.sql import execute
    from glm.store import blobs

    artifact = await generate(studio_db, "audio_overview", speech_profile="tones")
    app = create_app(registry=studio_db.registry)
    pool = await studio_db.registry.pool(studio_db.slug)
    original_connect = pool._connect
    original_stream = blobs.stream
    new_connections = 0
    cancelled_reads = 0
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def counted_connect():
        nonlocal new_connections
        new_connections += 1
        return await original_connect()

    async def delayed_read(conn, sha, chunk_size=65536, *, start=0, end=None):
        nonlocal cancelled_reads
        entered.set()
        try:
            # A real cancellable Oracle call while the slice owns a session. Unlike
            # receiving the first byte, this barrier proves the client leaves mid-read.
            await execute(conn, "begin dbms_session.sleep(0.2); end;")
            async for piece in original_stream(conn, sha, chunk_size, start=start, end=end):
                yield piece
        except asyncio.CancelledError:
            cancelled_reads += 1
            raise
        finally:
            finished.set()

    monkeypatch.setattr(pool, "_connect", counted_connect)
    monkeypatch.setattr(blobs, "stream", delayed_read)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    server_task = asyncio.create_task(server.serve(sockets=[sock]))
    url = f"/api/v1/notebooks/{studio_db.slug}/artifacts/{artifact['id']}/audio"
    try:
        async with asyncio.timeout(10):
            while not server.started:  # noqa: ASYNC110 - uvicorn exposes a boolean
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            assert (await client.head(url)).status_code == 200
            new_connections = 0
            for index in range(10):
                entered.clear()
                finished.clear()
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(
                    (
                        f"GET {url} HTTP/1.1\r\nHost: localhost\r\nRange: bytes={index}-\r\n\r\n"
                    ).encode()
                )
                await writer.drain()
                async with asyncio.timeout(10):
                    await reader.readuntil(b"\r\n\r\n")
                    await entered.wait()
                    writer.close()
                    await writer.wait_closed()
                    await finished.wait()
                    while pool.busy:  # noqa: ASYNC110 - await registry cleanup
                        await asyncio.sleep(0.01)
                assert (await client.head(url)).status_code == 200
        print(
            f"10 mid-Oracle-read disconnects: cancelled_reads={cancelled_reads}; "
            f"new_connections={new_connections}; reconnects_per_seek={new_connections / 10:.1f}"
        )
        assert cancelled_reads == 0 and new_connections == 0
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, 10)
        sock.close()
        await app.state.token_usage.close()
