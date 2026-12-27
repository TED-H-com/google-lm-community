"""Persisted JSON survives removed fields, including nested request-shaped data."""

import asyncio
import json

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args
from pydantic import ValidationError

from glm.db.sql import execute, one, transaction
from glm.dto import ScheduleSpec
from glm.jobs.context import JobContext
from glm.store import ingestion, jobs, schedules, studio
from glm.studio.service import Generation
from glm.studio.types import Create, ScheduleBody, StudioScheduleView


@pytest.mark.parametrize("detail", [False, True], ids=["listing", "detail"])
async def test_artifact_without_job_keeps_state_and_null_progress(
    db: Sandbox, detail: bool
) -> None:
    from glm.api.app import create_app

    db.registry.settings.auth_disabled = True
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        await execute(conn, "update artifacts set job_id=null where id=:id", {"id": artifact["id"]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(registry=db.registry), raise_app_exceptions=False
        ),
        base_url="http://local",
    ) as client:
        base = f"/api/v1/notebooks/{db.slug}/artifacts"
        response = await client.get(f"{base}/{artifact['id']}" if detail else base)
    assert response.status_code == 200, response.text
    row = response.json() if detail else response.json()["items"][0]
    assert row["id"] == artifact["id"]
    assert row["state"] == "queued"
    assert row["job_id"] is None
    assert row["progress"] is None


@pytest.mark.parametrize("state", ["queued", "running"])
@pytest.mark.parametrize("action", ["cancel", "events", "delete"])
async def test_pending_artifact_without_job(db: Sandbox, state: str, action: str) -> None:
    from glm.api.app import create_app

    db.registry.settings.auth_disabled = True
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        await execute(
            conn,
            "update artifacts set job_id=null, state=:state where id=:id",
            {"state": state, "id": artifact["id"]},
        )
    path = f"/api/v1/notebooks/{db.slug}/artifacts/{artifact['id']}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url="http://local",
    ) as client:
        if action == "events":
            # ASGITransport buffers the response until the stream closes.
            async with asyncio.timeout(10):
                response = await client.get(path + "/events")
            assert response.status_code == 200
            event_id, event, data = response.text.strip().splitlines()
            assert event_id.startswith("id: ") and event == "event: artifact.progress"
            assert json.loads(data.removeprefix("data: ")) == {
                "id": artifact["id"],
                "state": state,
                "progress": None,
                "error": None,
            }
        elif action == "delete":
            assert (await client.delete(path)).status_code == 204
            assert (await client.get(path)).status_code == 404
        else:
            cancelled = await client.post(path + "/cancel")
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["state"] == "cancelled"
            assert cancelled.json()["job_id"] is None
            resumed = await client.post(path + "/resume")
            assert resumed.status_code == 202, resumed.text
            assert resumed.json()["state"] == "queued"
            assert resumed.json()["job_id"] not in (None, artifact["job_id"])


@pytest.mark.parametrize("jobless", [True, False])
async def test_cancel_failed_artifact_preserves_state(db: Sandbox, jobless: bool) -> None:
    from glm.api.app import create_app

    db.registry.settings.auth_disabled = True
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        aid = artifact["id"]
        await execute(
            conn, "update jobs set state='failed' where id=:id", {"id": artifact["job_id"]}
        )
        await execute(
            conn,
            "update artifacts set state='failed',job_id=:job where id=:id",
            {"id": aid, "job": None if jobless else artifact["job_id"]},
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url="http://local",
    ) as client:
        response = await client.post(f"/api/v1/notebooks/{db.slug}/artifacts/{aid}/cancel")
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "failed"
    # A joined failed job can mask a destructive change to the stored state.
    async with db.connection() as conn:
        stored = await one(conn, "select state from artifacts where id=:id", {"id": aid})
        assert stored == {"state": "failed"}


async def _wait_for_row_lock(db: Sandbox, pending: asyncio.Task[object]) -> None:
    async with asyncio.timeout(10), oracledb.connect_async(**admin_args()) as admin:
        while not pending.done():
            if await one(
                admin,
                """select sid from v$session where username=:u and state='WAITING'
                and event='enq: TX - row lock contention'""",
                {"u": db.config.user},
            ):
                break
            await asyncio.sleep(0.02)
    assert not pending.done()


@pytest.mark.parametrize("jobless", [True, False])
async def test_cancel_waits_for_resume(db: Sandbox, jobless: bool) -> None:
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        aid = artifact["id"]
        await studio.cancel(conn, aid)
        if jobless:
            await execute(conn, "update artifacts set job_id=null where id=:id", {"id": aid})

    async def cancel() -> dict:
        async with db.connection() as other, transaction(other):
            return await studio.cancel(other, aid)

    # Hold the replacement job uncommitted until Oracle sees cancel waiting for
    # a row lock. An unlocked first read would still see the old job (or null).
    async with asyncio.TaskGroup() as group:
        async with db.connection() as conn, transaction(conn):
            resumed = await studio.resume(conn, aid, "test")
            claimed = await jobs.claim(conn, "worker", 120) if not jobless else None
            pending = group.create_task(cancel())
            await _wait_for_row_lock(db, pending)

    cancelled = pending.result()
    assert cancelled["state"] == "cancelled"
    assert cancelled["job_id"] == resumed["job_id"]
    async with db.connection() as conn, transaction(conn):
        job = await jobs.get(conn, resumed["job_id"])
        assert job is not None
        assert job.state == "cancelled"
        if jobless:
            assert await jobs.claim(conn, "worker", 120) is None
        else:
            assert claimed is not None and claimed.id == job.id
            with pytest.raises(jobs.LeaseLost):
                await studio.publish(conn, claimed, aid, {}, "stale", [], {})
        assert (await studio.get(conn, aid))["state"] == "cancelled"


@pytest.mark.parametrize("action", ["resume", "delete"])
async def test_save_note_lock_order(db: Sandbox, action: str) -> None:
    async with asyncio.timeout(30):
        async with db.connection() as conn, transaction(conn):
            artifact = await studio.create(conn, Create(kind="faq"), "test")
            aid = artifact["id"]
            job = await jobs.claim(conn, "worker", 120)
            assert job is not None
            await studio.publish(conn, job, aid, {}, "ready", [], {})
            await jobs.complete(conn, job)

        async def compete() -> None:
            async with db.connection() as other, transaction(other):
                if action == "resume":
                    with pytest.raises(
                        ValueError, match="Only failed or cancelled artifacts can resume"
                    ):
                        await studio.resume(other, aid, "test")
                else:
                    await studio.delete(other, aid)

        async with asyncio.TaskGroup() as group:
            async with db.connection() as conn, transaction(conn):
                await studio.lock_note(conn, aid)
                pending = group.create_task(compete())
                await _wait_for_row_lock(db, pending)
                # ingest.create takes this lock while save_note still holds the artifact.
                await ingestion.lock_notebook(conn)
                assert not pending.done()

        if action == "delete":
            async with db.connection() as conn:
                with pytest.raises(KeyError, match=aid):
                    await studio.get(conn, aid)


async def test_cancelled_artifact_rejects_publication(db: Sandbox) -> None:
    # A database may already contain the old cancel/resume race's inconsistent pair.
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        aid = artifact["id"]
        await execute(conn, "update artifacts set state='cancelled' where id=:id", {"id": aid})
        claimed = await jobs.claim(conn, "worker", 120)
        assert claimed is not None
        with pytest.raises(jobs.LeaseLost):
            await studio.publish(conn, claimed, aid, {}, "stale", [], {})
        assert (await studio.cancel(conn, aid))["state"] == "cancelled"
        job = await jobs.get(conn, claimed.id)
        assert job is not None and job.state == "cancelled"


async def test_stored_artifact_response_ignores_removed_keys(db: Sandbox) -> None:
    from glm.api.app import create_app

    db.registry.settings.auth_disabled = True
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        params = {**artifact["parameters"], "removed_parameter": True}
        params["hosts"][0]["removed_host_key"] = True
        await execute(
            conn,
            "update artifacts set parameters=:p where id=:id",
            {"p": params, "id": artifact["id"]},
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(registry=db.registry), raise_app_exceptions=False
        ),
        base_url="http://local",
    ) as client:
        created = await client.post(
            "/api/v1/notebooks/test/artifacts", json={"kind": "faq", "parameters": params}
        )
        assert created.status_code == 422
        response = await client.get("/api/v1/notebooks/test/artifacts/" + artifact["id"])
    assert response.status_code == 200, response.text
    returned = response.json()["parameters"]
    assert "removed_parameter" not in returned
    assert "removed_host_key" not in returned["hosts"][0]


@pytest.mark.parametrize("reader", ["generation", "regenerate", "schedule", "enable", "view"])
async def test_stored_studio_extra_keys(db: Sandbox, reader: str) -> None:
    async with db.connection() as conn, transaction(conn):
        artifact = await studio.create(conn, Create(kind="faq"), "test")
        params = {**artifact["parameters"], "removed_parameter": True}
        params["hosts"] = [{"name": "Alex", "removed_host_key": True}, {"name": "Jamie"}]
        await execute(
            conn,
            "update artifacts set parameters=:p where id=:id",
            {"p": params, "id": artifact["id"]},
        )
        spec = {"daily_at": "09:00", "timezone": "Asia/Taipei", "removed_schedule_key": True}
        schedule = await schedules.upsert(
            conn,
            "studio:old",
            "studio.scheduled",
            ScheduleSpec(daily_at="09:00"),
            {"artifact_id": artifact["id"]},
        )
        await execute(
            conn, "update schedules set spec=:s where id=:id", {"s": spec, "id": schedule.id}
        )
    async with db.connection() as conn, transaction(conn):
        stored = await studio.get(conn, artifact["id"])
        if reader == "generation":
            job = await jobs.get(conn, stored["job_id"])
            assert job is not None
            generation = Generation(JobContext(db.registry, "test", job), stored, {})
            assert generation.params.hosts[0].name == "Alex"
        elif reader == "regenerate":
            fresh = await studio.regenerate(conn, stored["id"], None, "test")
            assert fresh["parameters"]["hosts"][0] == {"name": "Alex", "voice": None}
        elif reader == "schedule":
            read = next(s for s in await schedules.list_schedules(conn) if s.id == schedule.id)
            assert read.spec.daily_at == "09:00"
        elif reader == "enable":
            read = await studio.schedule_set_enabled(conn, schedule.id, True)
            assert read["enabled"]
        else:
            read = (await studio.schedule_list(conn))["items"][0]
            assert StudioScheduleView.model_validate(read).spec.daily_at == "09:00"
    with pytest.raises(ValidationError):
        Create.model_validate({"kind": "faq", "parameters": params})
    with pytest.raises(ValidationError):
        ScheduleBody.model_validate({"name": "strict", "spec": spec})


@pytest.mark.parametrize("kind", ["studio.scheduled", "learn.run"])
async def test_stored_job_request_extra_keys(db: Sandbox, kind: str) -> None:
    from glm.jobs.handlers.studio import scheduled
    from glm.learn.settings import RunInput
    from glm.store import learn

    request = {
        "kind": "faq",
        "removed_request_key": True,
        "parameters": {"removed_parameter": True},
    }
    payload = (
        {"request": request}
        if kind == "studio.scheduled"
        else {
            "dry_run": True,
            "removed_option": True,
            "scheduled": False,
        }
    )
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, kind, payload)
        job = await jobs.claim(conn, "stored-reader", lease_seconds=60, kinds={kind})
        assert job is not None
    if kind == "studio.scheduled":
        result = await scheduled(JobContext(db.registry, "test", job), job.payload)
        async with db.connection() as conn:
            artifact = await studio.get(conn, result["artifact_id"])
        assert artifact["kind"] == "faq"
        assert "removed_parameter" not in artifact["parameters"]
        with pytest.raises(ValidationError):
            Create.model_validate(request)
    else:
        async with db.connection() as conn, transaction(conn):
            result = await learn.start_run(conn, job)
        assert result is not None and result["state"] == "dry_run"
        with pytest.raises(ValidationError):
            RunInput.model_validate(payload)
