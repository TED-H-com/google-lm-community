"""The fence query parameter skips a replay of the current revision."""

import hashlib

from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_publish import BASE, TEXT, body, credential, evidence_fields, finish, receipt_row
from test_publish_fence import acknowledgement, conflict

from glm.db.sql import one

FALSE_FENCE = (None, "false", "0", "no", "off")


def params(fence: str | None) -> dict[str, str] | None:
    return None if fence is None else {"fence": fence}


async def ready_document(db: Sandbox, client, headers, key: str) -> dict:
    created = await client.put(BASE + "/documents/" + key, headers=headers, json=body())
    assert created.status_code == 202, created.text
    await finish(db, created.json()["receipt"])
    return created.json()


async def test_f2_put_of_unchanged_content_is_the_next_revision(db: Sandbox):
    headers = await credential(db)
    digest = hashlib.sha256(TEXT.encode()).hexdigest()
    async with client_for(db) as client:
        first = await ready_document(db, client, headers, "article")
        replay = await client.put(BASE + "/documents/article", headers=headers, json=body(1))
        assert (
            replay.status_code == 202
            and replay.content
            == (
                await client.put(BASE + "/documents/article", headers=headers, json=body(1))
            ).content
        )
        assert replay.json() == {**first, **evidence_fields()}
        accepted = await client.put(
            BASE + "/documents/article",
            headers=headers,
            json=body(1),
            params={"fence": "true"},
        )
        assert accepted.status_code == 202, accepted.text
        second = acknowledgement(accepted.json(), 2)
        assert second["version"] > 1 and second != first
        row = await receipt_row(db, second["receipt"])
        async with db.connection() as conn:
            job = present(await one(conn, "select * from jobs where id=:id", {"id": row["job_id"]}))
            source = present(
                await one(
                    conn,
                    "select current_version from sources where id=:id",
                    {"id": row["source_id"]},
                )
            )
        assert job["dedupe_key"] == f"source.ingest:{row['source_id']}:{digest}"
        assert (
            job["payload"]["reason"] == "update" and job["payload"]["source_id"] == row["source_id"]
        )
        assert int(source["current_version"]) == 1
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
        async with db.connection() as conn:
            done = present(
                await one(conn, "select state from jobs where id=:id", {"id": row["job_id"]})
            )
            version = present(
                await one(
                    conn,
                    "select current_version from sources where id=:id",
                    {"id": row["source_id"]},
                )
            )
            evidence = present(
                await one(
                    conn,
                    "select state, evidence_version from publish_receipts where id=:id",
                    {"id": second["receipt"]},
                )
            )
        assert done["state"] == "succeeded" and int(version["current_version"]) == 1
        assert evidence["state"] == "ready" and int(evidence["evidence_version"]) == 1
        late = await client.put(
            BASE + "/documents/article", headers=headers, json=body(1, TEXT + " more")
        )
        assert late.status_code == 409 and late.json() == conflict(2)
        again = await client.put(
            BASE + "/documents/article",
            headers=headers,
            json=body(1),
            params={"fence": "true"},
        )
        assert again.status_code == 202 and again.json() == {**second, **evidence_fields()}


async def test_f2_delete_of_a_retraction_writes_the_next_one(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        created = await client.put(BASE + "/documents/article", headers=headers, json=body())
        assert created.status_code == 202, created.text
        first = await client.delete(BASE + "/documents/article?expected_version=1", headers=headers)
        assert acknowledgement(first.json(), 2)
        replay = await client.delete(
            BASE + "/documents/article?expected_version=2", headers=headers
        )
        assert replay.content == first.content
        nxt = await client.delete(
            BASE + "/documents/article",
            headers=headers,
            params={"expected_version": "2", "fence": "true"},
        )
        assert nxt.status_code == 200, nxt.text
        third = acknowledgement(nxt.json(), 3)
        assert third["version"] > 2 and third != first.json()
        late = await client.put(BASE + "/documents/article", headers=headers, json=body(2))
        assert late.status_code == 409 and late.json() == conflict(3)


async def test_f2_fence_keeps_hold_progress_and_identity(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        await ready_document(db, client, headers, "file")
        identity = await client.put(
            BASE + "/documents/file",
            headers=headers,
            json=body(1, provenance="derived"),
            params={"fence": "true"},
        )
        assert identity.status_code == 409 and identity.json() == conflict(
            1, "publish_identity_conflict"
        )
        held = await ready_document(db, client, headers, "held")
        source_id = (await receipt_row(db, held["receipt"]))["source_id"]
        edited = await client.put(
            "/api/v1/notebooks/test/sources/" + source_id + "/text",
            headers=OWNER,
            json={"text": "Owner replacement"},
        )
        assert edited.status_code == 202, edited.text
        blocked_put = await client.put(
            BASE + "/documents/held",
            headers=headers,
            json=body(1),
            params={"fence": "true"},
        )
        blocked_delete = await client.delete(
            BASE + "/documents/held",
            headers=headers,
            params={"expected_version": "1", "fence": "true"},
        )
        assert blocked_put.json() == blocked_delete.json() == conflict(1, "publish_owner_modified")
        busy = await client.put(BASE + "/documents/busy", headers=headers, json=body())
        assert busy.status_code == 202, busy.text
        in_progress = await client.put(
            BASE + "/documents/busy",
            headers=headers,
            json=body(1, "other"),
            params={"fence": "true"},
        )
        assert in_progress.status_code == 409 and in_progress.json() == conflict(
            1, "publish_in_progress"
        )


async def test_f3_false_fence_matches_the_omitted_parameter(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        await ready_document(db, client, headers, "article")
        put_answers = []
        for fence in FALSE_FENCE:
            response = await client.put(
                BASE + "/documents/article",
                headers=headers,
                json=body(1),
                params=params(fence),
            )
            put_answers.append(response.content)
        assert len(set(put_answers)) == 1

        created = await client.put(BASE + "/documents/gone", headers=headers, json=body())
        assert created.status_code == 202, created.text
        removed = await client.delete(BASE + "/documents/gone?expected_version=1", headers=headers)
        assert removed.status_code == 200, removed.text
        delete_answers = []
        for fence in FALSE_FENCE:
            response = await client.delete(
                BASE + "/documents/gone",
                headers=headers,
                params={"expected_version": "2", **(params(fence) or {})},
            )
            delete_answers.append(response.content)
        assert len(set(delete_answers)) == 1

        await ready_document(db, client, headers, "kind")
        identity_answers = []
        for fence in FALSE_FENCE:
            response = await client.put(
                BASE + "/documents/kind",
                headers=headers,
                json=body(1, provenance="derived"),
                params=params(fence),
            )
            identity_answers.append(response.content)
        assert len(set(identity_answers)) == 1
        assert b"publish_identity_conflict" in identity_answers[0]

        held = await ready_document(db, client, headers, "held")
        source_id = (await receipt_row(db, held["receipt"]))["source_id"]
        assert (
            await client.put(
                "/api/v1/notebooks/test/sources/" + source_id + "/text",
                headers=OWNER,
                json={"text": "Owner replacement"},
            )
        ).status_code == 202
        hold_answers = []
        for fence in FALSE_FENCE:
            put = await client.put(
                BASE + "/documents/held", headers=headers, json=body(1), params=params(fence)
            )
            deleted = await client.delete(
                BASE + "/documents/held",
                headers=headers,
                params={"expected_version": "1", **(params(fence) or {})},
            )
            hold_answers.append(put.content)
            hold_answers.append(deleted.content)
        assert len(set(hold_answers)) == 1
        assert b"publish_owner_modified" in hold_answers[0]

        assert (
            await client.put(BASE + "/documents/busy", headers=headers, json=body())
        ).status_code == 202
        busy_answers = []
        for fence in FALSE_FENCE:
            response = await client.put(
                BASE + "/documents/busy",
                headers=headers,
                json=body(1, "other"),
                params=params(fence),
            )
            busy_answers.append(response.content)
        assert len(set(busy_answers)) == 1
        assert b"publish_in_progress" in busy_answers[0]
