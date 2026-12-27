"""Receipt storage and admission regressions from the publisher review."""

import json

import pytest
from conftest import Sandbox, present
from test_api_exposure import client_for
from test_ingest_pipeline import claimed, work
from test_publish import BASE, body, credential, finish, receipt_row

from glm.db.sql import one
from glm.store import ingestion, jobs


def upload(data: bytes, media="text/plain", expected=None):
    declaration = body(expected, title="Publisher file", media_type=media)
    declaration.pop("text")
    return {"document": (None, json.dumps(declaration)), "file": ("document.bin", data, media)}


@pytest.mark.parametrize("running", [False, True])
async def test_retract_persists_cancelled_receipt(db: Sandbox, running):
    headers = await credential(db)
    async with client_for(db) as client:
        accepted = (
            await client.put(BASE + "/documents/report", headers=headers, json=body())
        ).json()
        if running:
            await claimed(db)
        response = await client.delete(
            BASE + "/documents/report?expected_version=1", headers=headers
        )
        assert response.status_code == 200
        row = await receipt_row(db, accepted["receipt"])
        assert (row["state"], row["failure_code"]) == ("cancelled", "cancelled")
        status = (
            await client.get(BASE + "/receipts/" + accepted["receipt"], headers=headers)
        ).json()
        assert status["state"] == "cancelled" and status["failure"] == {"code": "cancelled"}


async def test_failed_update_clears_ready_source_status_detail(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        first = (
            await client.put(
                BASE + "/documents/report", headers=headers, files=upload(b"Good previous evidence")
            )
        ).json()
        source_id = await finish(db, first["receipt"])
        failed = (
            await client.put(
                BASE + "/documents/report",
                headers=headers,
                files=upload(b"not-a-valid-pdf", "application/pdf", 1),
            )
        ).json()
        await finish(db, failed["receipt"], fail=True)
        async with db.connection() as conn:
            source = present(
                await one(
                    conn,
                    "select status,status_detail,current_version from sources where id=:id",
                    {"id": source_id},
                )
            )
            assert source == {"status": "ready", "status_detail": None, "current_version": 1}
            assert (await ingestion.version(conn, source_id))[
                "text_content"
            ] == "Good previous evidence"


@pytest.mark.parametrize(
    "text", ["é" * 4, "é" * 4, "̈́" * 2], ids=["utf8", "nfc-contraction", "nfc-expansion"]
)
async def test_json_text_limit_matches_worker_at_boundary(db: Sandbox, monkeypatch, text):
    monkeypatch.setenv("GLM_PUBLISH_MAX_TEXT_MB", str(8 / 1048576))
    headers = await credential(db)
    async with client_for(db) as client:
        boundary = await client.put(
            BASE + "/documents/exact", headers=headers, json=body(text=text)
        )
        assert boundary.status_code == 202, boundary.text
        source_id = await finish(db, boundary.json()["receipt"])
        async with db.connection() as conn:
            assert len((await ingestion.version(conn, source_id))["text_content"].encode()) == 8
        over = await client.put(
            BASE + "/documents/over", headers=headers, json=body(text=text + "a")
        )
        assert over.status_code == 413, over.text
        assert over.json()["code"] == "input_too_large"
        async with db.connection() as conn:
            assert await one(conn, "select count(*) n from publish_receipts") == {"n": 1}
            assert await one(conn, "select count(*) n from blobs") == {"n": 1}


@pytest.mark.parametrize("failure", ["input_too_large", "unsupported_media"])
async def test_deterministic_publisher_input_failure_is_terminal(db: Sandbox, monkeypatch, failure):
    monkeypatch.setenv("GLM_PUBLISH_MAX_TEXT_MB", str(8 / 1048576))
    headers = await credential(db)
    data, media = (
        (b"x" * 9, "text/plain")
        if failure == "input_too_large"
        else (b"\x00\x01\xff", "application/x-unknown")
    )
    async with client_for(db) as client:
        response = await client.put(
            BASE + "/documents/report", headers=headers, files=upload(data, media)
        )
        assert response.status_code == 202, response.text
        accepted = response.json()
        await work(db)
        row = await receipt_row(db, accepted["receipt"])
        async with db.connection() as conn:
            job = present(await jobs.get(conn, row["job_id"]))
            assert job.state == "failed" and job.attempts == 1
        status = (await client.get(BASE + "/documents/report", headers=headers)).json()
        assert status["state"] == "failed" and status["failure"] == {"code": failure}
