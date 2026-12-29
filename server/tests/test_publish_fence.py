"""Fence for a publisher key that has no document, against real Oracle."""

import asyncio
import re
from pathlib import Path

import oracledb
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_publish import BASE, body, credential, evidence_fields, finish

from glm.archive.export import export_file
from glm.archive.restore import restore_file
from glm.db.sql import one, rows, transaction
from glm.dto import SourceCreate, TokenCreate
from glm.ingest import publish_service, service
from glm.ingest.publish_models import TextDeclaration
from glm.store import audit, blobs, ingestion, jobs, publish, tokens

RECEIPT = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
NOT_FOUND_KEY = "theirs"


def conflict(version: int, code: str = "publish_version_conflict") -> dict:
    return {
        "type": "about:blank",
        "title": "Publish conflict",
        "status": 409,
        "code": code,
        "current_version": version,
    }


def acknowledgement(payload: dict, version: int) -> dict:
    assert set(payload) == {"receipt", "version", "accepted"}
    assert RECEIPT.fullmatch(payload["receipt"])
    assert payload == {"receipt": payload["receipt"], "version": version, "accepted": True}
    return payload


def retracted_status(payload: dict, receipt: str, *, document: bool = True) -> None:
    assert payload == {
        "receipt": receipt,
        "version": 1,
        **({"approved": False} if document else {}),
        "state": "retracted",
        "failure": None,
    }
    assert "owner_changed" not in payload


async def document_row(db: Sandbox, doc_key: str, producer: str = "curator"):
    async with db.connection() as conn:
        return await one(
            conn,
            """select d.*, p.name producer_name from publish_documents d
            join publish_producers p on p.id=d.producer_id
            where p.name=:producer and d.doc_key=:key""",
            {"producer": producer, "key": doc_key},
        )


async def test_t2_fence_is_a_retraction_without_bytes(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        fenced = await client.delete(BASE + "/documents/fence?expected_version=0", headers=headers)
        assert fenced.status_code == 200, fenced.text
        fence = acknowledgement(fenced.json(), 1)
        status = await client.get(BASE + "/documents/fence", headers=headers)
        by_receipt = await client.get(BASE + "/receipts/" + fence["receipt"], headers=headers)
        assert status.status_code == by_receipt.status_code == 200
        retracted_status(status.json(), fence["receipt"])
        retracted_status(by_receipt.json(), fence["receipt"], document=False)
        live = await client.put(BASE + "/documents/live", headers=headers, json=body())
        assert live.status_code == 202, live.text
        ordinary = await client.delete(BASE + "/documents/live?expected_version=1", headers=headers)
        assert ordinary.status_code == 200, ordinary.text
        assert set(fence) == set(ordinary.json())
    async with db.connection() as conn:
        doc = present(await document_row(db, "fence"))
        assert doc["source_id"] is None and int(doc["revision"]) == 1
        assert int(doc["replay_allowed"]) == 0 and doc["hold_reason"] is None
        receipt = present(
            await one(conn, "select * from publish_receipts where id=:id", {"id": fence["receipt"]})
        )
        assert receipt["operation"] == "retract" and receipt["state"] == "retracted"
        assert int(receipt["revision"]) == 1 and receipt["job_id"] is None
        assert receipt["source_id"] is None and receipt["fingerprint"] is None
        stored = present(
            await one(
                conn,
                """select
                (select count(*) from publish_receipts where document_id=:d) receipts,
                (select count(*) from sources where publisher_document_id=:d) sources,
                (select count(*) from jobs j join publish_receipts r on r.job_id=j.id
                   where r.document_id=:d) jobs,
                (select count(*) from blobs b where exists (
                   select 1 from source_versions v join sources s on s.id=v.source_id
                   where s.publisher_document_id=:d and v.raw_sha256=b.sha256)) blobs
                from dual""",
                {"d": doc["id"]},
            )
        )
        assert [int(stored[name]) for name in ("receipts", "sources", "jobs", "blobs")] == [
            1,
            0,
            0,
            0,
        ]
        listed = await audit.list_entries(conn, limit=50)
        matched = [item for item in listed.items if item.detail.get("doc_key") == "fence"]
        assert len(matched) == 1
        assert matched[0].action == "publish.retract"
        assert matched[0].detail["version"] == 1
        assert matched[0].detail["receipt"] == fence["receipt"]
        assert matched[0].detail["producer"] == "curator"
        assert matched[0].detail["doc_key"] == "fence"
        assert set(matched[0].detail) - {"client_ip"} == {
            "producer",
            "producer_id",
            "doc_key",
            "version",
            "receipt",
        }


async def test_t3_fenced_key_is_an_ordinary_retracted_document(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        fenced = await client.delete(
            BASE + "/documents/article?expected_version=0", headers=headers
        )
        assert fenced.status_code == 200, fenced.text
        fence = acknowledgement(fenced.json(), 1)
        missing = await client.put(BASE + "/documents/article", headers=headers, json=body())
        assert missing.status_code == 409 and missing.json() == conflict(1)
        again0 = await client.delete(
            BASE + "/documents/article?expected_version=0", headers=headers
        )
        again1 = await client.delete(
            BASE + "/documents/article?expected_version=1", headers=headers
        )
        assert again0.json() == again1.json() == fence
        assert again0.content == again1.content == fenced.content
        accepted = await client.put(BASE + "/documents/article", headers=headers, json=body(1))
        assert accepted.status_code == 202, accepted.text
        second = acknowledgement(accepted.json(), 2)
        await finish(db, second["receipt"])
        ready = await client.get(BASE + "/documents/article", headers=headers)
        assert ready.json() == {
            "receipt": second["receipt"],
            "version": 2,
            "state": "ready",
            "failure": None,
            "approved": False,
            **evidence_fields(),
        }
        by_receipt = await client.get(BASE + "/receipts/" + fence["receipt"], headers=headers)
        retracted_status(by_receipt.json(), fence["receipt"], document=False)
    async with db.connection() as conn:
        retracts = await rows(
            conn,
            """select r.revision from publish_receipts r
            join publish_documents d on d.id=r.document_id
            join publish_producers p on p.id=d.producer_id
            where p.name='curator' and d.doc_key='article' and r.operation='retract'""",
        )
        assert [int(r["revision"]) for r in retracts] == [1]
        doc = present(await document_row(db, "article"))
        assert doc["source_id"] is not None and int(doc["revision"]) == 2


INVALID_PUT = (
    b'{"type":"about:blank","title":"Invalid publish request",'
    b'"status":422,"code":"invalid_publish_request"}'
)


async def test_put_expected_zero_on_an_absent_key_stays_invalid(db: Sandbox):
    headers = await credential(db)
    omitted = {key: value for key, value in body().items() if key != "expected_version"}
    async with client_for(db) as client:
        zero = await client.put(BASE + "/documents/never", headers=headers, json=body(0))
        async with db.connection() as conn:
            listed = await audit.list_entries(conn, limit=200)
        assert listed.next_cursor is None
        zero_rows = [
            (item.action, item.detail.get("version"), item.detail.get("code"))
            for item in listed.items
            if item.detail.get("doc_key") == "never"
        ]
        missing = await client.put(BASE + "/documents/never", headers=headers, json=omitted)
        assert zero.status_code == missing.status_code == 422
        assert zero.content == missing.content == INVALID_PUT
    assert await document_row(db, "never") is None
    assert zero_rows == [("publish.reject", None, "invalid_publish_request")]


async def tracked(db: Sandbox, doc_key: str):
    doc = present(await document_row(db, doc_key))
    async with db.connection() as conn:
        jobs = present(
            await one(
                conn,
                """select count(*) n from jobs j
                join publish_receipts r on r.job_id=j.id
                where r.document_id=:id""",
                {"id": doc["id"]},
            )
        )
        listed = await audit.list_entries(conn, limit=200)
    assert listed.next_cursor is None
    audits = [
        (item.action, item.detail.get("version"), item.detail.get("code"))
        for item in listed.items
        if item.detail.get("doc_key") == doc_key
    ]
    return int(doc["revision"]), int(jobs["n"]), audits


async def test_put_expected_zero_is_refused_on_ready_held_fenced_and_retracted_keys(db: Sandbox):
    headers = await credential(db)
    keys = ("ready", "held", "fenced", "retracted")
    async with client_for(db) as client:
        ready = await client.put(BASE + "/documents/ready", headers=headers, json=body())
        assert ready.status_code == 202, ready.text
        await finish(db, ready.json()["receipt"])
        held = await client.put(BASE + "/documents/held", headers=headers, json=body())
        assert held.status_code == 202, held.text
        source_id = await finish(db, held.json()["receipt"])
        edited = await client.put(
            "/api/v1/notebooks/test/sources/" + source_id + "/text",
            headers=OWNER,
            json={"text": "Owner replacement"},
        )
        assert edited.status_code == 202, edited.text
        fenced = await client.delete(BASE + "/documents/fenced?expected_version=0", headers=headers)
        assert fenced.status_code == 200, fenced.text
        created = await client.put(BASE + "/documents/retracted", headers=headers, json=body())
        assert created.status_code == 202, created.text
        removed = await client.delete(
            BASE + "/documents/retracted?expected_version=1", headers=headers
        )
        assert removed.status_code == 200, removed.text
        before = {key: await tracked(db, key) for key in keys}
        refused = [
            await client.put(BASE + "/documents/" + key, headers=headers, json=body(0))
            for key in keys
        ]
        assert [
            (key, item.status_code, item.content) for key, item in zip(keys, refused, strict=True)
        ] == [(key, 422, INVALID_PUT) for key in keys]
        assert {key: await tracked(db, key) for key in keys} == {
            key: (revision, jobs, [*audits, ("publish.reject", None, "invalid_publish_request")])
            for key, (revision, jobs, audits) in before.items()
        }


async def test_t4_absent_positive_version_matches_another_producers_404(db: Sandbox):
    headers, other = await credential(db), await credential(db, "other")
    async with client_for(db) as client:
        theirs = await client.put(BASE + "/documents/" + NOT_FOUND_KEY, headers=other, json=body())
        assert theirs.status_code == 202, theirs.text
        foreign = await client.get(BASE + "/documents/" + NOT_FOUND_KEY, headers=headers)
        missing = await client.delete(
            BASE + "/documents/absent?expected_version=1", headers=headers
        )
        higher = await client.delete(BASE + "/documents/absent?expected_version=5", headers=headers)
        assert foreign.status_code == missing.status_code == higher.status_code == 404
        assert missing.content == higher.content == foreign.content
        assert await document_row(db, "absent") is None


async def test_t5_expected_zero_on_a_document_follows_retraction(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        live = await client.put(BASE + "/documents/live", headers=headers, json=body())
        assert live.status_code == 202, live.text
        refused = await client.delete(BASE + "/documents/live?expected_version=0", headers=headers)
        assert refused.status_code == 409 and refused.json() == conflict(1)
        source_id = await finish(db, live.json()["receipt"])
        edited = await client.put(
            "/api/v1/notebooks/test/sources/" + source_id + "/text",
            headers=OWNER,
            json={"text": "Owner replacement"},
        )
        assert edited.status_code == 202, edited.text
        held = await client.delete(BASE + "/documents/live?expected_version=0", headers=headers)
        assert held.status_code == 409 and held.json() == conflict(1, "publish_owner_modified")
        fenced = await client.delete(BASE + "/documents/gone?expected_version=0", headers=headers)
        fence = acknowledgement(fenced.json(), 1)
        repeated = await client.delete(BASE + "/documents/gone?expected_version=0", headers=headers)
        assert repeated.content == fenced.content
        put = await client.put(BASE + "/documents/later", headers=headers, json=body())
        assert put.status_code == 202, put.text
        retracted = await client.delete(
            BASE + "/documents/later?expected_version=1", headers=headers
        )
        assert acknowledgement(retracted.json(), 2)
        stale = await client.delete(BASE + "/documents/later?expected_version=0", headers=headers)
        assert stale.status_code == 409 and stale.json() == conflict(2)
        assert fence["receipt"] != retracted.json()["receipt"]


async def test_t6_fence_and_first_put_serialize(db: Sandbox):
    headers = await credential(db)
    outcomes = {"put": 0, "fence": 0}
    async with client_for(db) as client:
        for round_ in range(20):
            key = f"race{round_}"
            deleted, put = await asyncio.gather(
                client.delete(BASE + f"/documents/{key}?expected_version=0", headers=headers),
                client.put(BASE + f"/documents/{key}", headers=headers, json=body()),
            )
            async with db.connection() as conn:
                count = present(
                    await one(
                        conn,
                        """select count(*) n from publish_documents d
                        join publish_producers p on p.id=d.producer_id
                        where p.name='curator' and d.doc_key=:key""",
                        {"key": key},
                    )
                )
            assert int(count["n"]) == 1, (round_, deleted.status_code, put.status_code)
            if put.status_code == 202 and deleted.status_code == 409:
                acknowledgement(put.json(), 1)
                assert deleted.json() == conflict(1)
                outcomes["put"] += 1
            elif deleted.status_code == 200 and put.status_code == 409:
                acknowledgement(deleted.json(), 1)
                assert put.json() == conflict(1)
                outcomes["fence"] += 1
            else:
                raise AssertionError(
                    (round_, deleted.status_code, deleted.text, put.status_code, put.text)
                )
    assert outcomes["put"] + outcomes["fence"] == 20
    # Started together, the DELETE reaches the notebook lock while the PUT is still
    # writing its temporary LOB, so these rounds are fence wins. Hold that lock and
    # let each side commit first while the other is waiting, and both answers occur.
    async with db.connection() as conn, transaction(conn):
        issued = await tokens.create(
            conn, TokenCreate(name="race", scopes=["ingest"], producer="curator")
        )
    token = issued.record

    async def wait_for(conn, key: str, expected: int | None, retracting: bool):
        reached = asyncio.Event()

        async def run() -> publish.Outcome:
            async with transaction(conn):
                reached.set()
                current = await publish.lock(conn, token, key)
                if retracting:
                    return await publish.retract(conn, current, 0)
                declaration = TextDeclaration.model_validate(body())
                raw = declaration.text.encode()
                digest, _ = publish_service.prepare(raw)
                decided = await publish.decide(
                    conn,
                    current,
                    expected,
                    declaration.fingerprint("text", digest),
                    declaration.stored("text"),
                )
                assert decided is not None
                return decided

        task = asyncio.create_task(run())
        await asyncio.wait_for(reached.wait(), 5)
        await asyncio.sleep(0.3)
        assert not task.done()
        return task

    async with db.connection() as winner, db.connection() as loser:
        async with transaction(winner):
            row = await publish.lock(winner, token, "put-wins")
            waiting = await wait_for(loser, "put-wins", 0, True)
            declaration = TextDeclaration.model_validate(body())
            raw = declaration.text.encode()
            digest, _ = publish_service.prepare(raw)
            lob = await winner.createlob(oracledb.DB_TYPE_BLOB)
            await lob.write(raw)
            await blobs.put_prepared(
                winner, lob, digest, len(raw), "text/markdown", submitted_info=True
            )
            created = await publish.accept(
                winner,
                row,
                declaration.stored("text"),
                declaration.fingerprint("text", digest),
                digest,
            )
        fenced = await asyncio.wait_for(waiting, 30)
    assert created.status == 202 and created.body["version"] == 1
    assert fenced.status == 409 and fenced.body == conflict(1)
    async with db.connection() as winner, db.connection() as loser:
        async with transaction(winner):
            row = await publish.lock(winner, token, "fence-wins")
            waiting = await wait_for(loser, "fence-wins", None, False)
            retracted = await publish.create_fence(winner, row)
        refused = await asyncio.wait_for(waiting, 30)
    assert retracted.status == 200 and retracted.body["version"] == 1
    assert refused.status == 409 and refused.body == conflict(1)


async def test_a_fence_stays_inside_its_producer(db: Sandbox):
    headers, other = await credential(db), await credential(db, "other")
    async with client_for(db) as client:
        fenced = await client.delete(BASE + "/documents/shared?expected_version=0", headers=headers)
        fence = acknowledgement(fenced.json(), 1)
        created = await client.put(BASE + "/documents/shared", headers=other, json=body())
        assert created.status_code == 202, created.text
        acknowledgement(created.json(), 1)
        own = await client.get(BASE + "/documents/shared", headers=headers)
        theirs = await client.get(BASE + "/documents/shared", headers=other)
        retracted_status(own.json(), fence["receipt"])
        assert theirs.json() == {
            "receipt": created.json()["receipt"],
            "version": 1,
            "state": "queued",
            "failure": None,
            "approved": False,
        }
        hidden = await client.get(BASE + "/receipts/" + fence["receipt"], headers=other)
        absent = await client.get(BASE + "/receipts/01K00000000000000000000000", headers=other)
        assert hidden.status_code == absent.status_code == 404
        assert hidden.content == absent.content
    own_row = present(await document_row(db, "shared"))
    other_row = present(await document_row(db, "shared", "other"))
    assert own_row["id"] != other_row["id"]
    assert own_row["source_id"] is None and other_row["source_id"] is not None


async def test_a_producer_over_its_byte_limit_can_fence(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        stored = await client.put(BASE + "/documents/stored", headers=headers, json=body())
        assert stored.status_code == 202, stored.text
        await finish(db, stored.json()["receipt"])
        changed = await client.patch(
            "/api/v1/notebooks/test/producers/curator",
            headers=OWNER,
            json={"max_stored_mb": 0.01},
        )
        assert changed.status_code == 204, changed.text
        refused = await client.put(BASE + "/documents/more", headers=headers, json=body())
        assert refused.status_code == 429
        assert refused.json() == {
            "type": "about:blank",
            "title": "Publish storage limit",
            "status": 429,
            "code": "publish_storage_limit",
        }
        fenced = await client.delete(BASE + "/documents/fence?expected_version=0", headers=headers)
        fence = acknowledgement(fenced.json(), 1)
        status = await client.get(BASE + "/documents/fence", headers=headers)
        retracted_status(status.json(), fence["receipt"])
    doc = present(await document_row(db, "fence"))
    assert doc["source_id"] is None


async def test_archive_keeps_a_fenced_key(db: Sandbox, target: Sandbox, tmp_path: Path):  # noqa: F811
    headers = await credential(db)
    async with client_for(db) as client:
        fenced = await client.delete(BASE + "/documents/fence?expected_version=0", headers=headers)
        fence = acknowledgement(fenced.json(), 1)
        original = await client.get(BASE + "/documents/fence", headers=headers)
        retracted_status(original.json(), fence["receipt"])
    path = tmp_path / "fence.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    result = await restore_file(db.registry, "target", path, settings=FAST)
    assert result["verification"]["ok"]
    async with target.connection() as conn, transaction(conn):
        rotated = await tokens.create(
            conn, TokenCreate(name="restored", scopes=["ingest"], producer="curator")
        )
    restored_headers = {"Authorization": "Bearer " + rotated.token}
    async with client_for(db) as client:
        status = await client.get(
            "/api/v1/notebooks/target/publish/documents/fence", headers=restored_headers
        )
        receipt = await client.get(
            "/api/v1/notebooks/target/publish/receipts/" + fence["receipt"],
            headers=restored_headers,
        )
    assert status.content == original.content
    retracted_status(receipt.json(), fence["receipt"], document=False)
    async with target.connection() as conn:
        doc = present(
            await one(
                conn,
                """select d.source_id, d.revision, r.operation, r.state, r.job_id
                from publish_documents d join publish_receipts r on r.document_id=d.id
                where d.doc_key='fence'""",
            )
        )
    assert doc["source_id"] is None and int(doc["revision"]) == 1
    assert doc["operation"] == "retract" and doc["state"] == "retracted" and doc["job_id"] is None


async def test_readers_of_a_document_without_a_source(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        fenced = await client.delete(BASE + "/documents/fence?expected_version=0", headers=headers)
        fence = acknowledgement(fenced.json(), 1)
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(kind="text", title="Ordinary", media_type="text/markdown"),
                b"ordinary text",
            )
            await jobs.cancel(conn, created["job"].id)
        source_id = created["source"]["id"]
        purged = await client.delete(
            "/api/v1/notebooks/test/sources/" + source_id + "?purge=true", headers=OWNER
        )
        assert purged.status_code == 204, purged.text
        async with db.connection() as conn, transaction(conn):
            await ingestion.maintain_passages_batch(conn, limit=10)
            await ingestion.maintain_originals_batch(conn, 30, limit=10)
        listing = await client.get("/api/v1/notebooks/test/sources", headers=OWNER)
        assert listing.status_code == 200 and listing.json()["items"] == []
        revoked = await client.delete(
            "/api/v1/notebooks/test/producers/curator/tokens", headers=OWNER
        )
        assert revoked.status_code == 204, revoked.text
        denied = await client.get(BASE + "/documents/fence", headers=headers)
        assert denied.status_code == 401
        fresh = await credential(db)
        status = await client.get(BASE + "/documents/fence", headers=fresh)
        by_receipt = await client.get(BASE + "/receipts/" + fence["receipt"], headers=fresh)
        retracted_status(status.json(), fence["receipt"])
        retracted_status(by_receipt.json(), fence["receipt"], document=False)
    doc = present(await document_row(db, "fence"))
    assert doc["source_id"] is None and int(doc["revision"]) == 1
    async with db.connection() as conn:
        still = present(
            await one(
                conn,
                """select r.id, d.source_id from publish_receipts r
                join publish_documents d on d.id=r.document_id where r.id=:id""",
                {"id": fence["receipt"]},
            )
        )
        assert still["id"] == fence["receipt"] and still["source_id"] is None
        gone = await one(conn, "select id from sources where id=:id", {"id": source_id})
        assert gone is None
