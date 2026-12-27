"""Publisher admission and locking reads respect archive restore fencing."""

import oracledb
import pytest
from conftest import Sandbox
from test_api_exposure import OWNER, client_for
from test_publish import BASE, body, credential, finish

from glm.db.sql import execute, one, transaction
from glm.dto import new_id
from glm.store import archive as archive_store
from glm.store import archive_fence


@pytest.mark.parametrize("mode", ["closed", "failed_mark"])
@pytest.mark.parametrize("operation", ["document", "receipt", "put", "delete"])
async def test_publisher_refuses_unverified_restore(db: Sandbox, mode, operation):
    headers = await credential(db)
    async with client_for(db) as client:
        accepted = (
            await client.put(BASE + "/documents/report", headers=headers, json=body())
        ).json()
        await finish(db, accepted["receipt"])
        async with db.connection() as conn:
            if mode == "closed":
                await archive_fence.close(conn)
            else:
                assert await archive_store.set_mark(
                    conn,
                    restore_id=new_id(),
                    state="failed",
                    phase="loading",
                    actor="user:test",
                    archive={},
                    target={},
                )
                # A failed restore mark must block reads even if its fence is open.
                await archive_fence.reopen(conn)
            await conn.commit()
        db.registry.invalidate(db.slug)
        owner = await client.get("/api/v1/notebooks/test/sources", headers=OWNER)
        assert owner.status_code == 409
        if operation == "document":
            response = await client.get(BASE + "/documents/report", headers=headers)
        elif operation == "receipt":
            response = await client.get(BASE + "/receipts/" + accepted["receipt"], headers=headers)
        elif operation == "put":
            response = await client.put(
                BASE + "/documents/report", headers=headers, json=body(1, "new")
            )
        else:
            response = await client.delete(
                BASE + "/documents/report?expected_version=1", headers=headers
            )
        assert response.status_code == 401, response.text
        assert response.json()["code"] == "unauthorized"


@pytest.mark.parametrize(
    "sql",
    [
        "select id from notebook for update",
        "select id from notebook for update nowait",
        "with n as (select id from notebook) select id from n for update skip locked",
    ],
)
async def test_archive_fence_precedes_locking_read(db: Sandbox, sql):
    async with db.connection() as writer:
        await one(writer, "select id from notebook")
        async with db.connection() as operator:
            await archive_fence.close(operator)
            await operator.commit()
        with pytest.raises(oracledb.DatabaseError, match="ORA-20091"):
            await one(writer, sql)
        # The refused request cannot retain notebook locks in a closed generation.
        async with oracledb.connect_async(**db.config.connect_args()) as probe:
            assert await one(probe, "select id from notebook for update nowait")


async def test_publisher_checks_credentials_before_readiness_and_keeps_warm_budget(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    headers = await credential(db)
    probes = 0
    original_probe = db.registry.probe

    async def spy_probe(slug: str):
        nonlocal probes
        probes += 1
        return await original_probe(slug)

    monkeypatch.setattr(db.registry, "probe", spy_probe)
    async with client_for(db) as client:
        db.registry.invalidate(db.slug)
        unauth = await client.get(BASE + "/documents/report")
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "unauthorized"
        assert probes == 0

        owner_unknown = await client.get(
            "/api/v1/notebooks/unknown/publish/documents/report", headers=OWNER
        )
        assert owner_unknown.status_code == 401
        assert owner_unknown.json()["code"] == "unauthorized"
        assert probes == 0

        db.registry.settings.readiness_ttl = 300
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update access_tokens set last_used_at=systimestamp")
        await client.get(BASE + "/documents/absent", headers=headers)
        assert probes == 1

        calls: list[str] = []
        original_execute = oracledb.AsyncCursor.execute

        async def counted(cursor, statement, *args, **kwargs):
            calls.append(" ".join(statement.split()))
            return await original_execute(cursor, statement, *args, **kwargs)

        monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
        created = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert created.status_code == 202
        assert len(calls) <= 8
        calls.clear()
        status = await client.get(BASE + "/documents/report", headers=headers)
        assert status.status_code == 200
        assert len(calls) == 2
        calls.clear()
        receipt = await client.get(BASE + "/receipts/" + created.json()["receipt"], headers=headers)
        assert receipt.status_code == 200
        assert len(calls) == 2
