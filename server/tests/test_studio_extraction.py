"""Oracle contracts for the extraction worker, durable restarts and the HTTP API."""
# ruff: noqa: F811

import asyncio
import json
from collections import Counter
from collections.abc import AsyncGenerator

import httpx
import pytest
from conftest import Sandbox
from test_studio import (
    generate,
    studio_db,  # noqa: F401
    wait_for_job,
)

from glm.api.app import create_app
from glm.db.sql import execute, transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.jobs.context import JobContext
from glm.jobs.handlers import studio as handler
from glm.jobs.worker import Worker
from glm.llm.base import Final, Options, Turn
from glm.store import ingestion, jobs, studio
from glm.studio import render
from glm.studio.fake import StudioFake
from glm.studio.service import studio_tokens
from glm.studio.types import Create, Parameters


def api(db: Sandbox) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url=f"http://test/api/v1/notebooks/{db.slug}/",
    )


async def test_extraction_regenerate_validates_merged_columns(studio_db: Sandbox) -> None:
    fields = ["價格", "Date", *(f"Column {i}" for i in range(10))]
    async with api(studio_db) as client:
        created = await client.post(
            "artifacts",
            json={
                "kind": "extraction",
                "parameters": {"fields": ["  價格 ", *fields[1:]]},
            },
        )
        assert created.status_code == 202
        original = created.json()
        other = (await client.post("artifacts", json={"kind": "briefing"})).json()
        for artifact, body in [
            (original, {"parameters": {"fields": []}}),
            (other, {"kind": "extraction"}),
            (other, {"kind": "extraction", "parameters": {"fields": []}}),
        ]:
            rejected = await client.post(f"artifacts/{artifact['id']}/regenerate", json=body)
            assert rejected.status_code == 422, rejected.text
        assert len((await client.get("artifacts")).json()["items"]) == 2
        regenerated = await client.post(
            f"artifacts/{original['id']}/regenerate",
            json={
                "parameters": {"focus": "今天"},
            },
        )
        assert regenerated.status_code == 202
        new = regenerated.json()
        assert new["id"] != original["id"]
        assert new["parameters"]["fields"] == fields
        assert new["parameters"]["focus"] == "今天"
        for artifact in [original, other]:
            await client.post(f"artifacts/{artifact['id']}/cancel")
        assert (
            await wait_for_job(studio_db, Worker(studio_db.registry), new["job_id"])
        ).state == "succeeded"
        ready = (await client.get(f"artifacts/{new['id']}")).json()
        assert len(ready["content"]["table"]) == 2
        for row in ready["content"]["table"]:
            assert [c["field"] for c in row["cells"]] == fields


async def test_extraction_repair_missing_and_citation_closure(
    studio_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: Counter[str] = Counter()

    async def stream(
        self: StudioFake, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Final, None]:
        payload = json.loads(turns[-1].content)
        column = payload["context_data"]["column"]
        attempts[column] += 1
        markers = [p["marker"] for p in payload["evidence"]]
        assert markers == [m["marker"] for m in payload["context_data"]["sources"]]
        units = []
        if column == "Shared":
            units = [
                {"text": "臺灣", "refs": markers, "quote": "臺灣團隊"},
                {"text": "limitations", "refs": [markers[0]], "quote": "limitations"},
            ]
        elif column == "Repair":
            value = "原始證據" if payload["repair"] else "lost in translation"
            units = [{"text": value, "refs": [r], "quote": "原始證據"} for r in markers]
        elif column == "Rejected":
            units = [{"text": "N/A", "refs": markers, "quote": "compared original"}]
        if column == "Malformed":
            yield Final('{"units":[]', "end_turn")
        else:
            yield Final(json.dumps({"units": units}), "end_turn")

    monkeypatch.setattr(StudioFake, "stream", stream)
    fields = ["Shared", "Repair", "Rejected", "Missing", "Malformed"]
    result = await generate(studio_db, "extraction", fields=fields)
    assert attempts == {"Shared": 1, "Repair": 2, "Rejected": 2, "Missing": 1, "Malformed": 2}
    assert result["accounting"]["dropped_units"] == 6
    assert result["accounting"]["verified_refs_after_repair"] == 2
    assert result["accounting"]["unverified_units"] == 0
    citations = {c["marker"]: c for c in result["citations"]}
    assert len(citations) == 4
    used = set()
    for row in result["content"]["table"]:
        assert [cell["value"] for cell in row["cells"]] == ["臺灣", "原始證據", None, None, None]
        assert row["incomplete_fields"] == ["Rejected", "Malformed"]
        for cell in row["cells"]:
            assert len(cell["refs"]) == int(cell["value"] is not None)
            for marker in cell["refs"]:
                assert citations[marker]["source_id"] == row["source_id"]
                assert cell["value"] in citations[marker]["quote"]
                used.add(marker)
    assert used == set(citations)
    assert {unit["text"] for unit in render.units(result["content"])} == {"臺灣", "原始證據"}
    for fmt in ("json", "markdown", "html", "csv"):
        data = render.export(result, fmt, studio_db.slug)[0].decode()
        for rejected in ("limitations", "compared original", "lost in translation", "N/A"):
            assert rejected not in data
        assert "incomplete" in data.lower() or "抽取未完成" in data


async def test_extraction_large_originals_cancel_resume(
    studio_db: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLM_STUDIO_CONTEXT_TOKENS", "5000")
    monkeypatch.setenv("GLM_STUDIO_OUTPUT_TOKENS", "640")
    worker = Worker(studio_db.registry)
    ids = []
    for i, price in enumerate(["$49/mo", "$87/mo", "$99/mo", "$71/mo"]):
        text = (
            "\n\n".join(
                f"第 {n} 段。研究團隊檢查原始來源並記錄限制。😀𠮷 Bilingual evidence from team {i}."
                for n in range(150 if i < 2 else 1)
            )
            + f"\n\n方案費用 {price}"
        )
        async with studio_db.connection() as conn, transaction(conn):
            result = await ingest.create(
                conn,
                SourceCreate(
                    kind="text",
                    title=f"原文 {i}",
                    media_type="text/markdown",
                    provenance="derived" if i == 2 else "original",
                    enabled=i != 3,
                ),
                text.encode(),
            )
            ids.append(result["source"]["id"])
        assert (await wait_for_job(studio_db, worker, result["job"].id)).state == "succeeded"

    async with studio_db.connection() as conn, transaction(conn):
        # Keep one selected, eligible row with no current chunk. Leave another unselected.
        empty = next(
            s["id"] for s in (await studio.source_options(conn))["items"] if s["id"] not in ids
        )
        await execute(conn, "update chunks set is_current=0 where source_id=:id", {"id": empty})
    calls: list[dict] = []
    started, closed = asyncio.Event(), asyncio.Event()

    async def stream(
        self: StudioFake, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Final, None]:
        payload = json.loads(turns[-1].content)
        assert payload["view"] == "extraction"
        assert studio_tokens(system + turns[-1].content) + options.max_output_tokens <= 5000
        calls.append(payload)
        if len(calls) == 2:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        units = [
            {"text": value, "refs": [p["marker"]], "quote": value}
            for p in payload["evidence"]
            for value in ["$49/mo", "$87/mo"]
            if value in p["text"]
        ]
        yield Final(json.dumps({"units": units}), "end_turn")

    monkeypatch.setattr(StudioFake, "stream", stream)
    async with api(studio_db) as client:
        body = {
            "kind": "extraction",
            "parameters": {"source_ids": [*ids, empty], "fields": ["Price"]},
        }
        estimate = (await client.post("artifacts/estimate", json=body)).json()
        assert estimate["source_basis"] == "originals" and estimate["map_calls"] == 0
        assert estimate["section_calls"] > 1 and estimate["source_count"] == 3
        assert estimate["within_budget"]
        created = (await client.post("artifacts", json=body)).json()
        identity = created["id"]
        await worker.tick()
        async with asyncio.timeout(20):
            await started.wait()
            cancelled = (await client.post(f"artifacts/{identity}/cancel")).json()
            assert cancelled["state"] == "cancelled" and not cancelled["content"]["table"]
            await worker.drain()
            await closed.wait()
        async with studio_db.connection() as conn, transaction(conn):
            saved = await studio.checkpoints(conn, identity)
            assert "section:0:0" in saved and "section:0:1" not in saved
            edit = await ingest.edit(conn, ids[1], "Updated to $999/mo", None, "test")
        assert (await wait_for_job(studio_db, worker, edit["job"].id)).state == "succeeded"
        resumed = (await client.post(f"artifacts/{identity}/resume")).json()
        assert resumed["job_id"] != created["job_id"]
        job = await wait_for_job(studio_db, Worker(studio_db.registry), resumed["job_id"])
        assert job.state == "succeeded", job
        ready = (await client.get(f"artifacts/{identity}")).json()
    async with studio_db.connection() as conn:
        steps = await studio.checkpoints(conn, identity)
        assert steps["section:0:0"] == saved["section:0:0"]
        manifest = steps["manifest"]["citations"]
        assert manifest == saved["manifest"]["citations"]
        source_tokens = sum(studio_tokens(c["quote"]) for c in manifest)
        assert source_tokens > 10000
        for c in ready["citations"]:
            version = await ingestion.version(conn, c["source_id"], c["version"])
            assert c["version"] == 1 and c["provenance"] == "original"
            assert version["text_content"][c["char_start"] : c["char_end"]] == c["quote"]
    assert calls[1] == calls[2]
    observed = []
    for call in [calls[0], *calls[2:]]:
        for p, source in zip(call["evidence"], call["context_data"]["sources"], strict=True):
            c = manifest[p["marker"] - 1]
            assert p == {"marker": c["marker"], "text": c["quote"]}
            assert source == {"marker": c["marker"], "source_id": c["source_id"]}
            observed.append(p["marker"])
    assert observed == [c["marker"] for c in manifest]
    assert {c["source_id"] for c in manifest} == set(ids[:2])
    rows = {r["source_id"]: r for r in ready["content"]["table"]}
    assert set(rows) == {*ids[:2], empty}
    for sid, value in zip(ids[:2], ["$49/mo", "$87/mo"], strict=True):
        cell = rows[sid]["cells"][0]
        assert cell["value"] == value and not rows[sid]["incomplete_fields"]
        assert (
            next(c for c in ready["citations"] if c["marker"] == cell["refs"][0])["source_id"]
            == sid
        )
    assert rows[empty]["incomplete_fields"] == ["Price"]
    assert rows[empty]["cells"] == [{"field": "Price", "value": None, "refs": []}]
    assert ready["accounting"]["mapped_groups"] == 0
    reserved = sum(v.get("budget_tokens", 0) for v in steps.values())
    assert reserved == ready["accounting"]["budget_tokens"] <= 600000
    print(
        f"Extraction snapshot: {len(manifest)} passages, {source_tokens} source tokens, "
        f"{len(calls)} calls including cancellation, {reserved} reserved tokens"
    )


async def test_extraction_expired_worker_restart(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lose a worker mid-call. The same job's next lease reads Oracle checkpoints."""
    started = asyncio.Event()
    columns: list[str] = []

    async def stream(
        self: StudioFake, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Final, None]:
        payload = json.loads(turns[-1].content)
        columns.append(payload["context_data"]["column"])
        if len(columns) == 2:
            started.set()
            await asyncio.Event().wait()
        yield Final('{"units":[]}', "end_turn")

    monkeypatch.setattr(StudioFake, "stream", stream)
    async with studio_db.connection() as conn, transaction(conn):
        artifact = await studio.create(
            conn, Create(kind="extraction", parameters=Parameters(fields=["A", "B"])), "test"
        )
        job = await jobs.claim(conn, "crashed-worker", 60, kinds={"studio.generate"})
        assert job is not None
    ctx = JobContext(studio_db.registry, studio_db.slug, job)
    task = asyncio.create_task(handler.generate(ctx, job.payload))
    try:
        async with asyncio.timeout(15):
            await started.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with studio_db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update jobs set lease_until=systimestamp-interval '1' minute where id=:id",
            {"id": job.id},
        )
        assert await jobs.requeue_expired(conn) == 1
        with pytest.raises(jobs.LeaseLost):
            await studio.checkpoint(conn, job, artifact["id"], "section:0:0", {})
    done = await wait_for_job(studio_db, Worker(studio_db.registry), job.id)
    assert done.state == "succeeded" and done.attempts == 2
    assert columns == ["A", "B", "B"]
    async with studio_db.connection() as conn:
        result = await studio.get(conn, artifact["id"])
        steps = await studio.checkpoints(conn, artifact["id"])
    assert result["accounting"]["dropped_units"] == 0
    assert not result["citations"] and all(
        not row["incomplete_fields"] for row in result["content"]["table"]
    )
    calls = [v for k, v in steps.items() if k.startswith("call:")]
    assert len(calls) == 3 and sum(not c["completed"] for c in calls) == 1
    assert result["accounting"]["budget_tokens"] == sum(c["budget_tokens"] for c in calls)


async def test_extraction_rejected_only_and_no_passages_are_explicit(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    async def stream(
        self: StudioFake, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Final, None]:
        nonlocal attempts
        attempts += 1
        yield Final('{"units":[{"text":"invented","refs":[1],"quote":"臺灣"}]}', "end_turn")

    monkeypatch.setattr(StudioFake, "stream", stream)
    rejected = await generate(studio_db, "extraction", fields=["Value"])
    assert attempts == rejected["accounting"]["dropped_units"] == 2
    async with studio_db.connection() as conn, transaction(conn):
        await execute(conn, "update chunks set is_current=0")
    empty = await generate(studio_db, "extraction", fields=["Value"])
    assert attempts == 2 and empty["accounting"]["budget_tokens"] == 0
    assert empty["accounting"]["dropped_units"] == 0
    for result in (rejected, empty):
        assert not result["citations"] and not render.units(result["content"])
        assert len(result["content"]["table"]) == 2
        for row in result["content"]["table"]:
            assert row["incomplete_fields"] == ["Value"]
            assert row["cells"] == [{"field": "Value", "value": None, "refs": []}]
        assert "抽取未完成" in result["markdown"] and "invented" not in result["markdown"]


async def test_extraction_tight_budget_rejected_before_call(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_STUDIO_TOTAL_TOKENS", "4096")
    async with api(studio_db) as client:
        body = {"kind": "extraction", "parameters": {"fields": ["A", "B"]}}
        estimate = (await client.post("artifacts/estimate", json=body)).json()
        assert not estimate["within_budget"] and estimate["estimated_total_tokens"] > 4096
        artifact = (await client.post("artifacts", json=body)).json()
        job = await wait_for_job(studio_db, Worker(studio_db.registry), artifact["job_id"])
        assert job.state == "failed" and "budget" in str(job.last_error)
        async with studio_db.connection() as conn:
            steps = await studio.checkpoints(conn, artifact["id"])
        assert list(steps) == ["manifest"]


@pytest.mark.parametrize("pending_delivery", [False, True])
async def test_retention_preserves_scheduled_extraction_history(
    studio_db: Sandbox, pending_delivery: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous dispatch and its notification can outlive the last schedule pointer."""
    from glm.store import channels, job_retention

    worker = Worker(studio_db.registry)
    worker.handlers.pop("channel.deliver")
    async with studio_db.connection() as conn, transaction(conn):
        if pending_delivery:
            config = studio_db.path.with_name("channels.toml")
            config.write_text(
                '[accounts.local]\nchannel="webhook"\nmode="webhook"\nsecret="env:TEST_WEBHOOK"\n'
            )
            monkeypatch.setenv("GLM_CHANNELS_FILE", str(config))
            monkeypatch.setenv("TEST_WEBHOOK", "x" * 32)
            await channels.bind(conn, "local", "webhook", "test")
        dispatch = await jobs.enqueue(
            conn,
            "studio.scheduled",
            {
                "name": "weekly",
                "request": {"kind": "extraction", "parameters": {"fields": ["Evidence"]}},
            },
        )
    completed = await wait_for_job(studio_db, worker, dispatch.id)
    assert completed.state == "succeeded" and completed.result
    generated = await wait_for_job(studio_db, worker, completed.result["job_id"])
    assert generated.state == "succeeded"
    async with studio_db.connection() as conn:
        (notice,) = [j for j in (await jobs.list_jobs(conn)).items if j.kind == "channel.notify"]
    notified = await wait_for_job(studio_db, worker, notice.id)
    assert notified.state == "succeeded" and notified.result
    assert notified.result["queued_bindings"] == int(pending_delivery)
    async with studio_db.connection() as conn, transaction(conn):
        await execute(
            conn,
            """update jobs set finished_at=systimestamp-interval '31' day
            where id in (:dispatch,:generated,:notice)""",
            {"dispatch": dispatch.id, "generated": generated.id, "notice": notice.id},
        )
        if pending_delivery:
            # The delivery remains queued after channel housekeeping retires the notice.
            await execute(
                conn,
                "update channel_notifications set created_at=systimestamp-interval '31' day",
            )
            assert (await channels.prune(conn))["notifications_deleted"] == 1
        preview = await job_retention.prune(conn)
        result = await job_retention.prune(conn, apply=True)
        assert preview["eligible_in_batch"] == result["deleted"] == 0
        for job in (dispatch, generated, notice):
            assert await jobs.get(conn, job.id) is not None, job.kind


async def test_extraction_continuation_keeps_unresolved_drops(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    async def stream(
        self: StudioFake, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Final, None]:
        payload = json.loads(turns[-1].content)
        calls.append(payload)
        first, second = [p["marker"] for p in payload["evidence"]]
        if len(calls) == 1:
            unit = {"text": "invented", "refs": [first], "quote": "原始證據"}
            yield Final(json.dumps({"units": [unit]}), "max_tokens")
        else:
            unit = {"text": "臺灣", "refs": [second], "quote": "臺灣團隊"}
            yield Final(json.dumps({"units": [unit]}), "end_turn")

    monkeypatch.setattr(StudioFake, "stream", stream)
    result = await generate(studio_db, "extraction", fields=["Place"])
    assert len(calls) == 2 and calls[1]["context_data"]["continuation"]
    assert result["accounting"]["dropped_units"] == 1
    assert result["provenance"] == "derived"
    missing, found = result["content"]["table"]
    assert missing["incomplete_fields"] == found["incomplete_fields"] == ["Place"]
    assert missing["cells"] == [{"field": "Place", "value": None, "refs": []}]
    (citation,) = result["citations"]
    assert citation["source_id"] == found["source_id"] and citation["quote"] == "臺灣團隊"
    assert found["cells"] == [{"field": "Place", "value": "臺灣", "refs": [citation["marker"]]}]
    for fmt in ("markdown", "html", "json", "csv"):
        data = render.export(result, fmt, studio_db.slug)[0].decode("utf-8-sig")
        assert "invented" not in data
        if fmt == "json":
            assert json.loads(data)["rows"] == [missing, found]
        elif fmt == "csv":
            assert all(line.endswith('"Place"') for line in data.splitlines()[1:])
        else:
            assert data.count("抽取未完成") == 2


async def test_late_extraction_failure_cannot_fail_a_resumed_job(
    studio_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.llm.base import Delta

    async with api(studio_db) as client:
        created = await client.post(
            "artifacts", json={"kind": "extraction", "parameters": {"fields": ["Price"]}}
        )
        artifact = created.json()
        path = f"artifacts/{artifact['id']}"

        async def late_failure(
            self: StudioFake, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta, None]:
            yield Delta("{")
            await client.post(f"{path}/cancel")
            await client.post(f"{path}/resume")
            raise ValueError("Late failure from the cancelled attempt")

        monkeypatch.setattr(StudioFake, "stream", late_failure)
        worker = Worker(studio_db.registry)
        await worker.tick()
        await worker.drain()
        current = (await client.get(path)).json()
        assert current["job_id"] != artifact["job_id"]
        async with studio_db.connection() as conn:
            resumed = await jobs.get(conn, current["job_id"])
            assert resumed and resumed.state == "queued"
        assert current["state"] == "queued"
