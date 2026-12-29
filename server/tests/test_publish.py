"""Publisher contract, retries, evidence and job recovery on real Oracle."""

import asyncio
import hashlib
import json

import pytest
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for

from glm.answer.types import Citation, ModelRef
from glm.db.sql import execute, one, rows, transaction
from glm.dto import SourceCreate, TokenCreate
from glm.ingest import service
from glm.jobs.context import JobContext
from glm.jobs.handlers.ingest import ingest
from glm.store import chat, chunks, ingestion, jobs, publish_control, sources, tokens

BASE = "/api/v1/notebooks/test/publish"
TEXT = "臺灣😀𠮷 original field evidence. The telescope observed three stars."


def evidence_fields(text: str = TEXT) -> dict[str, str | int]:
    return {"content_sha256": hashlib.sha256(text.encode()).hexdigest(), "chars": len(text)}


def body(expected=None, text=TEXT, **overrides):
    return {
        "expected_version": expected,
        "text": text,
        "title": "Field report",
        "media_type": "text/markdown",
        "provenance": "original",
        **overrides,
    }


async def credential(db: Sandbox, name="curator"):
    async with db.connection() as conn, transaction(conn):
        token = await tokens.create(
            conn, TokenCreate(name="publisher", scopes=["ingest"], producer=name)
        )
    return {"Authorization": "Bearer " + token.token}


async def receipt_row(db: Sandbox, receipt: str):
    async with db.connection() as conn:
        result = present(
            await one(conn, "select * from publish_receipts where id=:id", {"id": receipt})
        )
    assert result is not None
    return result


async def finish(db: Sandbox, receipt: str, *, fail=False):
    row = await receipt_row(db, receipt)
    async with db.connection() as conn, transaction(conn):
        if fail:
            await execute(
                conn, "update jobs set max_attempts=1 where id=:id", {"id": row["job_id"]}
            )
        job = await jobs.claim(conn, "publisher-test", 60, kinds={"source.ingest"})
    assert job is not None and job.id == row["job_id"]
    try:
        result = await ingest(JobContext(db.registry, db.slug, job), job.payload)
    except Exception as exc:
        assert fail
        async with db.connection() as conn, transaction(conn):
            await jobs.fail(conn, job, str(exc))
    else:
        assert not fail
        async with db.connection() as conn, transaction(conn):
            await jobs.complete(conn, job, result)
    return row["source_id"]


async def test_document_approval(db: Sandbox) -> None:
    headers = await credential(db)
    path = BASE + "/documents/note"
    async with db.connection() as conn, transaction(conn):
        await publish_control.configure(conn, "curator", None, "user:owner", can_attest=True)
    async with client_for(db) as client:

        async def check(approved: bool) -> None:
            single = (await client.get(path, headers=headers)).json()
            assert single["approved"] is approved
            listing = (await client.get(BASE + "/documents", headers=headers)).json()
            assert listing["items"] == [{"doc_key": "note", **single}]
            receipt = await client.get(BASE + "/receipts/" + single["receipt"], headers=headers)
            assert receipt.json() == {k: v for k, v in single.items() if k != "approved"}

        first = await client.put(
            path, headers=headers, json=body(provenance="derived", approved=True)
        )
        await finish(db, first.json()["receipt"])
        await check(True)
        second = await client.put(
            path, headers=headers, json=body(1, "New draft", provenance="derived")
        )
        sid = await finish(db, second.json()["receipt"])
        await check(False)
        async with db.connection() as conn, transaction(conn):
            await sources.set_approval(conn, sid, 2, "user:owner", "owner")
        await check(True)
        deleted = await client.delete(path + "?expected_version=2", headers=headers)
        assert deleted.status_code == 200
        await check(False)


async def test_publish_cas_retries_and_citations(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        first = await client.put(BASE + "/documents/article", headers=headers, json=body())
        assert first.status_code == 202, first.text
        accepted = first.json()
        assert set(accepted) == {"receipt", "version", "accepted"} and accepted["version"] == 1
        retry = await client.put(BASE + "/documents/article", headers=headers, json=body())
        assert retry.status_code == 202 and retry.json() == accepted
        busy = await client.put(
            BASE + "/documents/article", headers=headers, json=body(1, "changed")
        )
        assert busy.status_code == 409 and busy.json()["code"] == "publish_in_progress"
        source_id = await finish(db, accepted["receipt"])
        ready = await client.get(BASE + "/receipts/" + accepted["receipt"], headers=headers)
        assert ready.json() == {
            "receipt": accepted["receipt"],
            "version": 1,
            "state": "ready",
            "failure": None,
            **evidence_fields(),
        }
        noop = await client.put(BASE + "/documents/article", headers=headers, json=body(1))
        assert noop.status_code == 202 and noop.json() == {**accepted, **evidence_fields()}
        async with db.connection() as conn, transaction(conn):
            chunk = (await chunks.list_version(conn, source_id, 1))[0]
            citation = Citation(
                marker=1,
                chunk_id=chunk.id,
                source_id=source_id,
                source_title="Field report",
                source_kind="text",
                provenance="original",
                version=1,
                char_start=0,
                char_end=5,
                page_from=None,
                page_to=None,
                heading_path=None,
                quote=TEXT[:5],
            )
            thread = await chat.create_thread(conn, "Citation")
            _, message = await chat.start_exchange(
                conn, thread.id, "Question", ModelRef(profile="fake", provider="fake", model="fake")
            )
            message.status, message.citations = "completed", [citation]
            await chat.finish(conn, message, {})
        second = await client.put(
            BASE + "/documents/article",
            headers=headers,
            json=body(1, TEXT + " A fourth star appeared."),
        )
        assert second.status_code == 202 and second.json()["version"] == 2, second.text
        await finish(db, second.json()["receipt"])
        previous = await client.get(BASE + "/receipts/" + accepted["receipt"], headers=headers)
        assert previous.json() == ready.json()
        current = await client.get(BASE + "/documents/article", headers=headers)
        listing = await client.get(BASE + "/documents", headers=headers)
        assert current.json() == {
            "receipt": second.json()["receipt"],
            "version": 2,
            "approved": False,
            "state": "ready",
            "failure": None,
            **evidence_fields(TEXT + " A fourth star appeared."),
        }
        assert listing.json()["items"] == [{"doc_key": "article", **current.json()}]
        stale = await client.put(BASE + "/documents/article", headers=headers, json=body())
        assert stale.status_code == 409 and stale.json()["current_version"] == 2
        async with db.connection() as conn:
            assert (await ingestion.version(conn, source_id, 1))["text_content"] == TEXT
            assert (await chat.get_message(conn, message.id)).citations[0].available
            assert await chunks.read_range(conn, source_id, 1, 0, 5) == TEXT[:5]
        deleted = await client.delete(
            BASE + "/documents/article?expected_version=2", headers=headers
        )
        assert deleted.status_code == 200 and deleted.json()["version"] == 3, deleted.text
        assert (
            await client.delete(BASE + "/documents/article?expected_version=2", headers=headers)
        ).json() == deleted.json()
        async with db.connection() as conn:
            saved = await chat.get_message(conn, message.id)
            assert saved.citations[0].quote == TEXT[:5] and not saved.citations[0].available
        recreate = await client.put(BASE + "/documents/article", headers=headers, json=body(3))
        assert recreate.status_code == 202 and recreate.json()["version"] == 4, recreate.text
        new_source = await finish(db, recreate.json()["receipt"])
        assert new_source != source_id
        async with db.connection() as conn:
            assert not (await chat.get_message(conn, message.id)).citations[0].available
            audit = await rows(
                conn, "select action,detail from audit_log where action like 'publish.%'"
            )
            assert {
                "publish.accept",
                "publish.version",
                "publish.replay",
                "publish.conflict",
                "publish.retract",
            } <= {r["action"] for r in audit}
            serialized = json.dumps(audit)
            assert "Field report" not in serialized and TEXT not in serialized
            assert all(
                r["detail"]["producer"] == "curator" and r["detail"]["doc_key"] == "article"
                for r in audit
            )


async def test_producer_isolation_duplicates_and_concurrent_cas(db: Sandbox):
    headers, other = await credential(db), await credential(db, "other")
    async with db.connection() as conn, transaction(conn):
        private = await service.create(
            conn,
            SourceCreate(kind="text", title="PRIVATE TITLE", media_type="text/markdown"),
            TEXT.encode(),
        )
        await jobs.cancel(conn, private["job"].id)
    async with client_for(db) as client:
        responses = await asyncio.gather(
            *[
                client.put(
                    BASE + "/documents/shared", headers=headers, json=body(text=TEXT + str(i))
                )
                for i in range(2)
            ]
        )
        assert sorted(r.status_code for r in responses) == [202, 409]
        unknown_receipt = ""
        for index, auth in enumerate((headers, other)):
            response = await client.put(BASE + "/documents/duplicate", headers=auth, json=body())
            assert response.status_code == 202, response.text
            assert "PRIVATE" not in response.text
            row = await receipt_row(db, response.json()["receipt"])
            assert row["source_id"] != private["source"]["id"]
            if index == 0:
                unknown_receipt = response.json()["receipt"]
            else:
                hidden = await client.get(BASE + "/receipts/" + unknown_receipt, headers=auth)
                absent = await client.get(
                    BASE + "/receipts/01K00000000000000000000000", headers=auth
                )
                assert hidden.status_code == absent.status_code == 404
                assert hidden.json() == absent.json()
        missing = await client.put(BASE + "/documents/absent", headers=other, json=body(1))
        assert missing.status_code == 409 and missing.json()["current_version"] is None


async def test_multipart_origin_and_input_contract(db: Sandbox, monkeypatch):
    headers = await credential(db)

    async def no_fetch(*args, **kwargs):
        pytest.fail("Publisher origin_url was fetched")

    monkeypatch.setattr("glm.jobs.handlers.ingest.fetch", no_fetch)
    async with client_for(db) as client:
        invalid = [
            {
                "text": "hello",
                "title": "x",
                "media_type": "text/markdown",
                "expected_version": None,
            },
            body(url="https://example.org/document"),
            body(origin_url="file:///private"),
            body(producer_metadata={"nested": {"a": {"b": {"c": {"d": 1}}}}}),
            body(restore=True),
            body(retry_of="a-receipt"),
        ]
        for value in invalid:
            response = await client.put(BASE + "/documents/invalid", headers=headers, json=value)
            assert response.status_code == 422, response.text
        declaration = body(origin_url="https://example.org/report")
        declaration.pop("text")
        declaration["media_type"] = "text/plain"
        response = await client.put(
            BASE + "/documents/file",
            headers=headers,
            files={
                "document": (None, json.dumps(declaration), "application/json"),
                "file": ("report.txt", TEXT.encode(), "text/plain"),
            },
        )
        assert response.status_code == 202, response.text
        source = await finish(db, response.json()["receipt"])
        detail = (
            await client.get("/api/v1/notebooks/test/sources/" + source, headers=OWNER)
        ).json()
        assert detail["origin_uri"] == declaration["origin_url"]
        conflict = await client.put(BASE + "/documents/file", headers=headers, json=body(1))
        assert (
            conflict.status_code == 409 and conflict.json()["code"] == "publish_identity_conflict"
        )
        async with db.connection() as conn:
            assert (
                present(
                    await one(
                        conn, "select count(*) n from audit_log where action='publish.reject'"
                    )
                )
            )["n"] == len(invalid)


async def test_failed_revision_and_commit_before_job_completion(db: Sandbox, monkeypatch):
    headers = await credential(db)
    async with client_for(db) as client:
        first = (await client.put(BASE + "/documents/item", headers=headers, json=body())).json()
        source_id = await finish(db, first["receipt"])
        original = ingest.__globals__["extract"]

        def broken(*args, **kwargs):
            raise RuntimeError("PRIVATE ERROR: a different notebook's title")

        monkeypatch.setattr("glm.jobs.handlers.ingest.extract", broken)
        failed = (
            await client.put(BASE + "/documents/item", headers=headers, json=body(1, "new input"))
        ).json()
        await finish(db, failed["receipt"], fail=True)
        result = (await client.get(BASE + "/documents/item", headers=headers)).json()
        assert result["state"] == "failed" and result["failure"] == {"code": "processing_failed"}
        async with db.connection() as conn:
            assert (await ingestion.detail(conn, source_id))["status"] == "ready"
            assert (await ingestion.version(conn, source_id))["text_content"] == TEXT
        retry = await client.put(
            BASE + "/documents/item", headers=headers, json=body(1, "new input")
        )
        assert retry.json() == failed
        monkeypatch.setattr("glm.jobs.handlers.ingest.extract", original)
        next_try = await client.put(
            BASE + "/documents/item", headers=headers, json=body(2, "new input")
        )
        assert next_try.status_code == 202 and next_try.json()["version"] == 3
        row = await receipt_row(db, next_try.json()["receipt"])
        async with db.connection() as conn, transaction(conn):
            job = await jobs.claim(conn, "worker", 60, kinds={"source.ingest"})
        assert job is not None and job.id == row["job_id"]
        context = JobContext(db.registry, db.slug, job)
        await ingest(
            context, job.payload
        )  # Simulate death after durable apply, before jobs.complete.
        monkeypatch.setattr("glm.jobs.handlers.ingest.extract", broken)
        result = await ingest(context, job.payload)
        assert result["version"] == 2
        async with db.connection() as conn, transaction(conn):
            await jobs.complete(conn, job, result)
            assert (
                present(
                    await one(
                        conn,
                        "select count(*) n from source_versions where source_id=:s",
                        {"s": source_id},
                    )
                )
            )["n"] == 2
