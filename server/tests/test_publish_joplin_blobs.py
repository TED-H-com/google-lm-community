"""Joplin cleanup respects queued ingestion references and notebook lock ordering."""

import hashlib

import oracledb
import pytest
from conftest import Sandbox, present
from test_api_exposure import client_for
from test_publish import BASE, body, credential, finish

from glm.db.sql import error_code, execute, one, transaction
from glm.store import blobs, jobs, joplin


@pytest.mark.parametrize("cleanup", ["purge", "finish_import"])
async def test_joplin_cleanup_retains_pending_publisher_blob(db: Sandbox, cleanup: str):
    headers = await credential(db)
    text = "shared-between-joplin-and-publisher"
    sha = hashlib.sha256(text.encode()).hexdigest()
    async with client_for(db) as client:
        response = await client.put(
            BASE + "/documents/shared", headers=headers, json=body(text=text)
        )
        assert response.status_code == 202
    async with db.connection() as conn, transaction(conn):
        if cleanup == "purge":
            ident = "0123456789abcdef0123456789abcdef"
            await execute(
                conn,
                """insert into joplin_history
                (path,seq,blob_sha256,sha256,mtime_s,written_at)
                values(:p,1,:sha,:sha,1,systimestamp)""",
                {"p": f".resource/{ident}", "sha": sha},
            )
            await joplin.purge(conn, ident, None)
        else:
            await jobs.enqueue(conn, "joplin.import", {"raw_sha256": sha})
            job = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
            await joplin.finish_import(conn, job, {"imported": 1})
        assert await blobs.get(conn, sha) == text.encode()
    await finish(db, response.json()["receipt"])


@pytest.mark.parametrize("cleanup", ["purge", "finish_import"])
async def test_joplin_cleanup_locks_notebook_before_writes(db: Sandbox, monkeypatch, cleanup: str):
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, b"unreferenced import")
        await jobs.enqueue(conn, "joplin.import", {"raw_sha256": blob.sha256})
        job = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
    original = joplin.execute
    checked = False

    async def locked_execute(conn, statement, binds=None):
        nonlocal checked
        if not checked:
            async with db.connection() as probe, transaction(probe):
                with pytest.raises(oracledb.DatabaseError) as exc:
                    await one(probe, "select id from notebook for update nowait")
                assert error_code(exc.value) == 54
            checked = True
        return await original(conn, statement, binds)

    monkeypatch.setattr(joplin, "execute", locked_execute)
    async with db.connection() as conn, transaction(conn):
        if cleanup == "purge":
            await joplin.purge(conn, "0123456789abcdef0123456789abcdef", None)
        else:
            await joplin.finish_import(conn, job, {"imported": 1})
            assert await blobs.get(conn, blob.sha256) is None
    assert checked


async def test_finish_import_retains_other_unfinished_import_input(db: Sandbox):
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, b"shared import archive")
        await jobs.enqueue(conn, "joplin.import", {"raw_sha256": blob.sha256})
        await jobs.enqueue(conn, "joplin.import", {"raw_sha256": blob.sha256})
        first = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
        await joplin.finish_import(conn, first, {"imported": 1})
        assert await blobs.exists(conn, blob.sha256)
        second = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
        await joplin.finish_import(conn, second, {"imported": 1})
        assert not await blobs.exists(conn, blob.sha256)
