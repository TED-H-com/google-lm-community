"""Accepted publisher review reproductions, exercised against real Oracle."""

import json

import oracledb
import pytest
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_ingest_pipeline import claimed, work
from test_ingest_pipeline import finish as finish_job
from test_publish import BASE, body, credential, finish, receipt_row

from glm.db.sql import one, transaction
from glm.ingest import service
from glm.jobs.handlers.reprocess import reprocess as reprocess_notebook
from glm.store import ingestion, jobs, sources


@pytest.mark.parametrize("scenario", ["initial", "changed", "same_bytes"])
@pytest.mark.parametrize("action", ["reprocess", "refresh", "all"])
async def test_owner_reprocess_preserves_pending_publication(db: Sandbox, scenario, action):
    headers = await credential(db)
    async with client_for(db) as client:
        expected = None
        if scenario != "initial":
            first = (
                await client.put(
                    BASE + "/documents/report",
                    headers=headers,
                    json=body(text="Body V1", title="Title V1"),
                )
            ).json()
            await finish(db, first["receipt"])
            expected = 1
        text = "Body V1" if scenario == "same_bytes" else "Body V2"
        accepted = (
            await client.put(
                BASE + "/documents/report",
                headers=headers,
                json=body(expected, text, title="Title V2"),
            )
        ).json()
        row = await receipt_row(db, accepted["receipt"])
        source_id, publication_job = row["source_id"], row["job_id"]
        path = "/api/v1/notebooks/test/sources/"
        if action == "all":
            response = await client.post(path + "reprocess?all=true", headers=OWNER)
            assert response.status_code == 202
            result = await finish_job(await claimed(db, "notebook.reprocess"), reprocess_notebook)
            assert result == {"queued": 0, "skipped": 0, "already_queued": 1}
        else:
            response = await client.post(path + source_id + "/" + action, headers=OWNER)
            assert response.status_code == 202
            assert response.json()["job"]["id"] == publication_job
        await work(db)
        status = await client.get(BASE + "/receipts/" + accepted["receipt"], headers=headers)
        assert status.json()["state"] == "ready"
        async with db.connection() as conn:
            source = present(await sources.get(conn, source_id))
            assert source.title == "Title V2"
            assert (await ingestion.version(conn, source_id))["text_content"] == text
            assert present(await jobs.get(conn, publication_job)).state == "succeeded"
        # A completed publication may still be reprocessed normally, without a hold.
        response = await client.post(path + source_id + "/reprocess", headers=OWNER)
        assert response.status_code == 202
        assert response.json()["job"]["id"] != publication_job
        assert response.json()["job"]["payload"]["reason"] == "reprocess"
        await work(db)
        assert (await client.get(BASE + "/documents/report", headers=headers)).json()[
            "state"
        ] == "ready"


async def test_owner_reprocess_reuses_running_publication(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        accepted = (
            await client.put(BASE + "/documents/report", headers=headers, json=body())
        ).json()
        row = await receipt_row(db, accepted["receipt"])
        context = await claimed(db)
        response = await client.post(
            "/api/v1/notebooks/test/sources/" + row["source_id"] + "/reprocess", headers=OWNER
        )
        assert response.status_code == 202
        assert response.json()["job"]["id"] == context.job.id
        await finish_job(context)
        assert (await client.get(BASE + "/documents/report", headers=headers)).json()[
            "state"
        ] == "ready"


async def test_owner_reprocess_locks_before_selecting_bytes(db: Sandbox, monkeypatch):
    headers = await credential(db)
    async with client_for(db) as client:
        accepted = (
            await client.put(BASE + "/documents/report", headers=headers, json=body())
        ).json()
    source_id = await finish(db, accepted["receipt"])
    original = ingestion.raw_info
    checked = False

    async def guarded(conn, source_id, version):
        nonlocal checked
        async with db.connection() as probe:
            with pytest.raises(oracledb.DatabaseError) as error:
                await one(probe, "select id from notebook for update nowait")
            assert error.value.args[0].code == 54
        checked = True
        return await original(conn, source_id, version)

    monkeypatch.setattr(ingestion, "raw_info", guarded)
    async with db.connection() as conn, transaction(conn):
        await service.reprocess(conn, source_id)
    assert checked


async def test_owner_reprocess_refuses_unaccepted_initial_publication(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    headers = await credential(db)
    monkeypatch.setenv("GLM_PUBLISH_MAX_TEXT_MB", "0.000008")
    declaration = {
        "expected_version": None,
        "title": "Oversized initial",
        "media_type": "text/plain",
        "provenance": "original",
    }
    async with client_for(db) as client:
        accepted = (
            await client.put(
                BASE + "/documents/oversized-v1",
                headers=headers,
                files={
                    "document": (None, json.dumps(declaration), "application/json"),
                    "file": ("oversized.txt", b"123456789", "text/plain"),
                },
            )
        ).json()
        row = await receipt_row(db, accepted["receipt"])
        source_id = row["source_id"]
        await work(db)
        status = (await client.get(BASE + "/documents/oversized-v1", headers=headers)).json()
        assert status["state"] == "failed"
        assert status["failure"] == {"code": "input_too_large"}
        path = "/api/v1/notebooks/test/sources/"
        direct = await client.post(path + source_id + "/reprocess", headers=OWNER)
        assert direct.status_code == 409
        assert direct.json()["code"] == "source_raw_missing"
        batch = await client.post(path + "reprocess?all=true", headers=OWNER)
        assert batch.status_code == 202
        result = await finish_job(await claimed(db, "notebook.reprocess"), reprocess_notebook)
        assert result == {"queued": 0, "skipped": 1, "already_queued": 0}
        await work(db)
        after = (await client.get(BASE + "/documents/oversized-v1", headers=headers)).json()
        assert after["state"] == "failed"
        assert after["failure"] == {"code": "input_too_large"}
        async with db.connection() as conn:
            source = present(await sources.get(conn, source_id))
            assert source.status == "failed"
            assert source.current_version is None


async def test_owner_reprocess_uses_succeeded_publisher_media_type(db: Sandbox):
    headers = await credential(db)
    payload = b"Plain text report"
    v1_decl = {
        "expected_version": None,
        "title": "Report V1",
        "media_type": "text/plain",
        "provenance": "original",
    }
    v2_decl = {
        "expected_version": 1,
        "title": "Report V2",
        "media_type": "application/pdf",
        "provenance": "original",
    }
    async with client_for(db) as client:
        first = (
            await client.put(
                BASE + "/documents/media-check",
                headers=headers,
                files={
                    "document": (None, json.dumps(v1_decl), "application/json"),
                    "file": ("report.txt", payload, "text/plain"),
                },
            )
        ).json()
        source_id = await finish(db, first["receipt"])
        second = (
            await client.put(
                BASE + "/documents/media-check",
                headers=headers,
                files={
                    "document": (None, json.dumps(v2_decl), "application/json"),
                    "file": ("report.pdf", payload, "application/pdf"),
                },
            )
        ).json()
        await finish(db, second["receipt"], fail=True)
        reproc = await client.post(
            "/api/v1/notebooks/test/sources/" + source_id + "/reprocess", headers=OWNER
        )
        assert reproc.status_code == 202
        assert reproc.json()["job"]["payload"]["media_type"] == "text/plain"
        await work(db)
        async with db.connection() as conn:
            source = present(await sources.get(conn, source_id))
            assert source.status == "ready"
            assert source.media_type == "text/plain"
            assert (await ingestion.version(conn, source_id))["text_content"] == payload.decode()
