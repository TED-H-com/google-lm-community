"""Owner holds and integration boundaries, using real notebook schemas."""

import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_ingest_pipeline import work
from test_publish import BASE, TEXT, body, credential, finish, receipt_row
from test_publish_tokens import SERVER

from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate, SourcePatch
from glm.ingest import service
from glm.jobs.context import JobContext
from glm.jobs.handlers.ingest import ingest
from glm.joplin import projection
from glm.joplin.format import Item
from glm.learn.runtime import Runtime as LearnRuntime
from glm.learn.service import refresh_source, run_watch
from glm.learn.settings import Policy, WatchInput
from glm.store import ingestion, jobs, joplin, learn, learn_content, notes, sources

CONTROL = "/api/v1/notebooks/test/producers/curator/documents/report/release"


async def test_owner_holds_release_and_disabled_choice(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/report", headers=headers, json=body())).json()
        sid = await finish(db, first["receipt"])
        attribution = {"producer": "curator", "doc_key": "report", "control": "producer"}
        detail = await client.get("/api/v1/notebooks/test/sources/" + sid, headers=OWNER)
        assert detail.json()["publisher"] == attribution
        listing = await client.get("/api/v1/notebooks/test/sources", headers=OWNER)
        assert listing.json()["items"][0]["publisher"] == attribution
        async with db.connection() as conn, transaction(conn):
            assert (
                present(present(await sources.get(conn, sid)).publisher).model_dump() == attribution
            )
            await sources.update(conn, sid, SourcePatch(enabled=False))
            reprocess = await service.reprocess(conn, sid, "user:cli")
            await jobs.cancel(conn, reprocess.id)
        pending = (
            await client.put(
                BASE + "/documents/report",
                headers=headers,
                json=body(1, "Publisher revision two"),
            )
        ).json()
        row = await receipt_row(db, pending["receipt"])
        async with db.connection() as conn, transaction(conn):
            old_job = await jobs.claim(conn, "stale", 60, kinds={"source.ingest"})
        assert old_job and old_job.id == row["job_id"]
        edited = await client.put(
            "/api/v1/notebooks/test/sources/" + sid + "/text",
            headers=OWNER,
            json={"text": "Owner replacement"},
        )
        assert edited.status_code == 202, edited.text
        stale = await ingest(JobContext(db.registry, db.slug, old_job), old_job.payload)
        assert stale.get("superseded")
        for submitted in (body(1, "Publisher revision two"), body(2)):
            blocked = await client.put(BASE + "/documents/report", headers=headers, json=submitted)
            assert blocked.status_code == 409 and blocked.json()["code"] == "publish_owner_modified"
        status = await client.get(BASE + "/documents/report", headers=headers)
        assert status.json()["state"] == "blocked"
        assert status.json()["failure"] == {"code": "owner_modified"}
        assert (
            await client.post(
                CONTROL, headers=headers, json={"expected_version": 2, "mode": "resume"}
            )
        ).status_code == 403
        assert (
            await client.post(
                CONTROL, headers=OWNER, json={"expected_version": 1, "mode": "resume"}
            )
        ).status_code == 409
        release = await client.post(
            CONTROL, headers=OWNER, json={"expected_version": 2, "mode": "resume"}
        )
        assert release.status_code == 204, release.text
        # Release invalidates both forms of replay, including the old accepted body.
        assert (
            await client.put(
                BASE + "/documents/report", headers=headers, json=body(1, "Publisher revision two")
            )
        ).status_code == 409
        third = await client.put(
            BASE + "/documents/report", headers=headers, json=body(2, "Publisher revision two")
        )
        assert third.status_code == 202 and third.json()["version"] == 3, third.text
        await finish(db, third.json()["receipt"])
        async with db.connection() as conn:
            assert not (present(await sources.get(conn, sid))).enabled
        deleted = await client.delete("/api/v1/notebooks/test/sources/" + sid, headers=OWNER)
        assert deleted.status_code == 204
        purged = await client.delete(
            "/api/v1/notebooks/test/sources/" + sid + "?purge=true", headers=OWNER
        )
        assert purged.status_code == 204
        blocked = await client.put(BASE + "/documents/report", headers=headers, json=body(3))
        assert blocked.json()["code"] == "publish_owner_deleted"
        assert (
            await client.post(
                CONTROL, headers=OWNER, json={"expected_version": 3, "mode": "resume"}
            )
        ).status_code == 409
        assert (
            await client.post(
                CONTROL, headers=OWNER, json={"expected_version": 3, "mode": "recreate"}
            )
        ).status_code == 204
        fourth = (
            await client.put(BASE + "/documents/report", headers=headers, json=body(3))
        ).json()
        new_sid = await finish(db, fourth["receipt"])
        assert new_sid != sid
        async with db.connection() as conn:
            assert not (present(await sources.get(conn, new_sid))).enabled
            assert (present(await one(conn, "select count(*) n from publish_receipts")))["n"] == 4


async def test_shared_delete_cli_and_bulk_revocation(db: Sandbox, tmp_path: Path):
    headers = await credential(db)
    rotated = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/report", headers=headers, json=body())).json()
        sid = await finish(db, first["receipt"])
        async with db.connection() as conn, transaction(conn):
            # Direct shared deletion, not only a router, leaves a hold.
            await sources.soft_delete(conn, sid)
        blocked = await client.put(BASE + "/documents/report", headers=headers, json=body(1))
        assert blocked.json()["code"] == "publish_owner_deleted"
        revoked = await client.delete(
            "/api/v1/notebooks/test/producers/curator/tokens", headers=OWNER
        )
        assert revoked.status_code == 204
        for auth in (headers, rotated):
            assert (await client.get(BASE + "/documents/report", headers=auth)).status_code == 401
    headers = await credential(db)
    process = await asyncio.create_subprocess_exec(
        "uv",
        "--directory",
        str(SERVER),
        "run",
        "glm",
        "token",
        "revoke",
        "test",
        "--producer",
        "curator",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0, (stdout, stderr)
    async with client_for(db) as client:
        assert (await client.get(BASE + "/documents/report", headers=headers)).status_code == 401


async def test_integrations_cannot_adopt_or_refresh_publisher(db: Sandbox):
    headers = await credential(db)
    origin = "https://example.org/publisher"
    async with client_for(db) as client:
        first = (
            await client.put(
                BASE + "/documents/report", headers=headers, json=body(origin_url=origin)
            )
        ).json()
    sid = await finish(db, first["receipt"])
    async with db.connection() as conn, transaction(conn):
        existing = present(await sources.get(conn, sid))
        assert existing
        ordinary = await service.create(
            conn,
            SourceCreate(
                kind="text", provenance="original", media_type="text/markdown", title="Ordinary"
            ),
            TEXT.encode(),
        )
        assert not ordinary["duplicate"] and ordinary["source"]["id"] != sid
        assert await learn_content.source_by_url(conn, origin) is None
        assert sid not in {r["id"] for r in await learn_content.url_sources(conn, 100)}
        assert (
            await learn.candidate(
                conn,
                url=origin,
                title="Independent discovery",
                snippet="Watch item",
                origin="watch",
                reason="watch_url",
                relevance=0.9,
            )
            is not None
        )
        await sources.update(conn, sid, SourcePatch(metadata={"notes_create_key": "collision"}))
        assert await notes.creation(conn, "collision") is None
        with pytest.raises(KeyError):
            await notes.snapshot(conn, sid)
        with pytest.raises(ValueError, match="Publisher"):
            await joplin.save_link(conn, "a" * 32, source_id=sid)
        await joplin.withdraw(conn, sid)
        await joplin.purge(conn, "a" * 32, sid)
        await ingestion.mark_derived(conn, sid)
        await learn.checked_source_refresh(conn, sid, 24, "integration error")
        await learn_content.save_guide_error(conn, sid, 1, "guide error")
        after = present(await sources.get(conn, sid))
        assert after and after.provenance == "original"
        assert after.metadata == {"notes_create_key": "collision"}
        # A corrupt historical link still cannot make projection edit/delete the source.
        item = Item("a" * 32, 1, "Joplin replacement", "Different text", {})
        await joplin.catalog_put(conn, item, "c" * 64, "joplin:test")
        await execute(
            conn,
            "insert into joplin_links(item_id,source_id) values(:i,:s)",
            {"i": item.id, "s": sid},
        )
        row = await joplin.catalog_item(conn, item.id)
        assert row
        assert (
            await projection.project(conn, row, projection.Graph([]), [], False)
            == "publisher_owned"
        )
        assert (present(await sources.get(conn, sid))).title == existing.title

    class NoFetch:
        async def get(self, *args, **kwargs):
            pytest.fail("Publisher origin was fetched")

    class Runtime:
        ctx = SimpleNamespace(connection=db.connection)

        async def checkpoint(self, key):
            return None

    runtime: Any = Runtime()
    fetcher: Any = NoFetch()
    assert (await refresh_source(runtime, fetcher, {"id": sid}))["skipped"]


async def test_owner_cli_text_replacement_sets_hold(db: Sandbox, tmp_path: Path):
    headers = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/report", headers=headers, json=body())).json()
    sid = await finish(db, first["receipt"])
    text = tmp_path / "replacement.md"
    text.write_text("Owner CLI replacement")
    process = await asyncio.create_subprocess_exec(
        "uv",
        "--directory",
        str(SERVER),
        "run",
        "glm",
        "source",
        "text",
        "test",
        sid,
        "--text",
        "Owner CLI replacement",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0, (stdout, stderr)
    async with client_for(db) as client:
        denied = await client.put(BASE + "/documents/report", headers=headers, json=body(1))
        assert denied.json()["code"] == "publish_owner_modified"


@pytest.mark.parametrize("integration", ["joplin", "notes"])
async def test_shared_blob_writers_obey_lock_order(db: Sandbox, monkeypatch, integration: str):
    from glm.store import blobs, publish

    headers = await credential(db)
    blob_written, publisher_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_put, real_lock = blobs.put, publish.lock

    async def pause_after_blob(*args, **kwargs):
        result = await real_put(*args, **kwargs)
        if not kwargs.get("submitted_info"):
            blob_written.set()
            await asyncio.wait_for(release.wait(), 10)
        return result

    async def entering(*args, **kwargs):
        publisher_entered.set()
        return await real_lock(*args, **kwargs)

    monkeypatch.setattr(blobs, "put", pause_after_blob)
    monkeypatch.setattr(publish, "lock", entering)
    async with db.connection() as conn, transaction(conn):
        await joplin.catalog_put(
            conn,
            Item("b" * 32, 1, "Shared bytes", TEXT, {}),
            hashlib.sha256(TEXT.encode()).hexdigest(),
            "joplin:test",
        )

    async with client_for(db) as client:

        async def ordinary():
            if integration == "joplin":
                async with db.connection() as conn, transaction(conn):
                    await projection.batch(conn)
            else:
                result = await client.post(
                    "/api/v1/notebooks/test/notes",
                    headers=OWNER,
                    json={"title": "Note", "text": TEXT, "provenance": "original"},
                )
                assert result.status_code == 202, result.text

        async def publisher():
            result = await client.put(BASE + "/documents/shared", headers=headers, json=body())
            assert result.status_code == 202, result.text

        ordinary_task = asyncio.create_task(ordinary())
        publish_task = None
        try:
            await asyncio.wait_for(blob_written.wait(), 10)
            publish_task = asyncio.create_task(publisher())
            await asyncio.wait_for(publisher_entered.wait(), 10)
            # Give a writer with the wrong lock order a chance to acquire the notebook.
            await asyncio.sleep(0.1)
            release.set()
            await asyncio.wait_for(asyncio.gather(ordinary_task, publish_task), 20)
        finally:
            release.set()
            for task in (ordinary_task, publish_task):
                if task and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (ordinary_task, publish_task) if task),
                return_exceptions=True,
            )
    async with db.connection() as conn:
        assert present(await one(conn, "select count(*) n from sources"))["n"] == 2


async def test_learning_intake_does_not_adopt_publisher(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/report", headers=headers, json=body())).json()
    publisher_id = await finish(db, first["receipt"])
    async with db.connection() as conn, transaction(conn):
        candidate = present(
            await learn.candidate(
                conn,
                url="https://example.org/independent",
                title="Independent watch item",
                snippet="",
                origin="watch",
                reason="watch_feed",
                relevance=0.9,
            )
        )
        await execute(
            conn, "update learn_inbox set state='accepted' where id=:id", {"id": candidate["id"]}
        )
        created = await service.create(
            conn,
            SourceCreate(
                kind="text",
                title="Independent watch item",
                created_by="learn",
                metadata={"learn": {"candidate_id": candidate["id"]}},
            ),
            TEXT.encode(),
        )
        source_id = created["source"]["id"]
        assert source_id != publisher_id
        await learn.accepted_source(conn, candidate["id"], source_id, None)
    await work(db)
    async with db.connection() as conn, transaction(conn):
        await learn.sync_inbox(conn)
        item = await learn.get(conn, "inbox", candidate["id"])
        assert item["state"] == "accepted" and item["source_id"] == source_id
        source = present(await sources.get(conn, source_id, include_deleted=True))
        assert source.deleted_at is None and source.enabled


async def test_url_watch_discovers_publisher_display_origin(db: Sandbox):
    origin = "https://example.org/display-origin"
    headers = await credential(db)
    async with client_for(db) as client:
        first = (
            await client.put(
                BASE + "/documents/report", headers=headers, json=body(origin_url=origin)
            )
        ).json()
    source_id = await finish(db, first["receipt"])
    async with db.connection() as conn, transaction(conn):
        watch = await learn.add_watch(conn, WatchInput(kind="url", target=origin))
        await jobs.enqueue(conn, "learn.test", {})
        job = present(await jobs.claim(conn, "publisher-watch", 300, kinds={"learn.test"}))
    runtime = LearnRuntime(JobContext(db.registry, db.slug, job), Policy(language="en"))

    class NoFetch:
        async def get(self, *args, **kwargs):
            pytest.fail("Discovering a URL watch must not refresh its publisher source")

    fetcher: Any = NoFetch()
    result = await run_watch(runtime, fetcher, watch)
    assert result == {"errors": [], "checked": 1, "candidates": 1}
    async with db.connection() as conn:
        item = present(
            await one(conn, "select source_id from learn_inbox where url=:url", {"url": origin})
        )
        assert item["source_id"] is None
        assert present(await sources.get(conn, source_id)).current_version == 1
