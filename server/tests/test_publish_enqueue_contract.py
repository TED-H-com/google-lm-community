"""The batched publisher enqueue must retain the ordinary ingestion queue contract."""

import pytest
from conftest import Sandbox, present
from test_api_exposure import client_for
from test_publish import BASE, body, credential, finish, receipt_row

from glm.db.sql import execute, one, transaction
from glm.ingest import service
from glm.store import jobs


@pytest.mark.parametrize("reason", ["create", "update"])
async def test_publish_accept_matches_ingest_enqueue(db: Sandbox, reason: str):
    headers = await credential(db)
    async with client_for(db) as client:
        if reason == "update":
            initial = await client.put(BASE + "/documents/contract", headers=headers, json=body())
            await finish(db, initial.json()["receipt"])
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "delete from schedules where name='ingest.maintain'")
        response = await client.put(
            BASE + "/documents/contract",
            headers=headers,
            json=body(1 if reason == "update" else None, "new evidence"),
        )
        assert response.status_code == 202
    receipt = await receipt_row(db, response.json()["receipt"])
    async with db.connection() as conn, transaction(conn):
        published = present(await jobs.get(conn, receipt["job_id"]))
        publication_request = present(
            await one(
                conn, "select * from source_ingest_requests where job_id=:id", {"id": published.id}
            )
        )
        publication_schedule = await one(
            conn, "select * from schedules where name='ingest.maintain'"
        )
        await jobs.cancel(conn, published.id)
        ordinary = await service.enqueue(
            conn,
            receipt["source_id"],
            published.payload["raw_sha256"],
            "text/markdown",
            reason,
            published.created_by,
        )
        ordinary_request = present(
            await one(
                conn, "select * from source_ingest_requests where job_id=:id", {"id": ordinary.id}
            )
        )
        generated = {"id", "created_at", "run_after"}
        assert published.model_dump(exclude=generated) == ordinary.model_dump(exclude=generated)
        assert {
            k: v for k, v in publication_request.items() if k not in {"job_id", "created_at"}
        } == {k: v for k, v in ordinary_request.items() if k not in {"job_id", "created_at"}}
        for job in (published, ordinary):
            assert (
                job.dedupe_key
                == f"source.ingest:{receipt['source_id']}:{job.payload['raw_sha256']}"
            )
            assert job.payload == {
                "source_id": receipt["source_id"],
                "raw_sha256": publication_request["raw_sha256"],
                "media_type": "text/markdown",
                "reason": reason,
            }
        ordinary_schedule = present(
            await one(conn, "select * from schedules where name='ingest.maintain'")
        )
        assert publication_schedule is not None
        assert publication_schedule == ordinary_schedule
