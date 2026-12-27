"""Producer-local admission limits, safe errors and measured Oracle statement counts."""

import asyncio
import json
import os
from pathlib import Path

import oracledb
import pytest
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_publish import BASE, body, credential, finish
from test_publish_tokens import SERVER

from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.ingest.publish_settings import PublishSettings
from glm.store import publish


async def test_pending_caps_shared_across_tokens(db: Sandbox):
    headers, rotated = await credential(db), await credential(db)
    async with client_for(db) as client:
        for n in range(4):
            result = await client.put(BASE + f"/documents/key{n}", headers=headers, json=body())
            assert result.status_code == 202, result.text
        retry = await client.put(BASE + "/documents/key0", headers=rotated, json=body())
        assert retry.status_code == 202
        busy = await client.put(BASE + "/documents/key0", headers=rotated, json=body(1, "changed"))
        assert busy.status_code == 409 and busy.json()["code"] == "publish_in_progress"
        capped = await client.put(BASE + "/documents/key4", headers=rotated, json=body())
        assert capped.status_code == 429 and capped.json()["code"] == "publish_pending_limit"
        assert (
            await client.delete(BASE + "/documents/key0?expected_version=1", headers=rotated)
        ).status_code == 200
        assert (
            await client.put(BASE + "/documents/key4", headers=rotated, json=body())
        ).status_code == 202


async def test_storage_caps_owner_api_cli_and_no_global_discount(db: Sandbox):
    headers = await credential(db)
    other = await credential(db, "other")
    async with client_for(db) as client:
        changed = await client.patch(
            "/api/v1/notebooks/test/producers/curator", headers=OWNER, json={"max_stored_mb": 0.01}
        )
        assert changed.status_code == 204, changed.text
        refused = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert refused.status_code == 429 and refused.json()["code"] == "publish_storage_limit"
        # An unrelated identical blob never changes the quota answer.
        async with db.connection() as conn, transaction(conn):
            await service.create(
                conn, SourceCreate(kind="text", media_type="text/markdown"), body()["text"].encode()
            )
        again = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert again.json() == refused.json()
        assert (
            await client.put(BASE + "/documents/report", headers=other, json=body())
        ).status_code == 202
    process = await asyncio.create_subprocess_exec(
        "uv",
        "--directory",
        str(SERVER),
        "run",
        "glm",
        "producer",
        "limits",
        "test",
        "curator",
        "--max-stored-mb",
        "2",
        env={**os.environ, "GLM_DATABASES_FILE": str(db.path)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0, (stdout, stderr)
    async with client_for(db) as client:
        assert (
            await client.put(BASE + "/documents/report", headers=headers, json=body())
        ).status_code == 202


async def test_upload_and_extracted_text_caps(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    headers = await credential(db)
    spool = tmp_path / "spool"
    monkeypatch.setenv("GLM_SPOOL_DIR", str(spool))
    monkeypatch.setenv("GLM_PUBLISH_MAX_UPLOAD_MB", str(30 / 1048576))
    monkeypatch.setenv("GLM_MAX_UPLOAD_MB", str(20 / 1048576))
    assert PublishSettings().max_bytes == 20
    async with client_for(db) as client:
        oversized = await client.put(
            BASE + "/documents/report", headers=headers, json=body(text="x" * 21)
        )
        assert oversized.status_code == 413 and oversized.json()["code"] == "input_too_large"
        descriptor = body()
        descriptor.pop("text")
        oversized = await client.put(
            BASE + "/documents/report",
            headers=headers,
            files={"document": (None, json.dumps(descriptor)), "file": ("x.md", b"x" * 21)},
        )
        assert oversized.status_code == 413
        assert not list(spool.iterdir())
        monkeypatch.setenv("GLM_MAX_UPLOAD_MB", "1")
        monkeypatch.setenv("GLM_PUBLISH_MAX_UPLOAD_MB", "1")
        monkeypatch.setenv("GLM_PUBLISH_MAX_TEXT_MB", str(10 / 1048576))
        refused = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert refused.status_code == 413 and refused.json()["code"] == "input_too_large"
        accepted = await client.put(
            BASE + "/documents/report",
            headers=headers,
            files={
                "document": (None, json.dumps(descriptor)),
                "file": ("text.md", body()["text"].encode()),
            },
        )
        assert accepted.status_code == 202, accepted.text
        await finish(db, accepted.json()["receipt"], fail=True)
        status = (await client.get(BASE + "/documents/report", headers=headers)).json()
        assert status["state"] == "failed" and status["failure"] == {"code": "input_too_large"}
        async with db.connection() as conn:
            assert (present(await one(conn, "select count(*) n from source_versions")))["n"] == 0


async def test_errors_never_return_infrastructure_details(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    headers = await credential(db)

    async def broken(*args, **kwargs):
        raise RuntimeError("OTHER NOTEBOOK CONTENT and ORA-private details")

    monkeypatch.setattr(publish, "status", broken)
    async with client_for(db) as client:
        failed = await client.get(BASE + "/documents/report", headers=headers)
        assert failed.status_code == 503
        assert failed.json() == {
            "type": "about:blank",
            "title": "Publisher unavailable",
            "status": 503,
            "code": "publish_unavailable",
        }
        assert failed.headers["cache-control"] == "no-store"
        invalid = await client.delete(
            BASE + "/documents/report?expected_version=secret", headers=headers
        )
        assert invalid.status_code == 422 and "secret" not in invalid.text


async def test_hot_path_statement_counts(db: Sandbox, monkeypatch: pytest.MonkeyPatch):
    headers = await credential(db)
    # Warm readiness, connections and last-used telemetry (amortized separately).
    db.registry.settings.readiness_ttl = 300
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update access_tokens set last_used_at=systimestamp")
    original = oracledb.AsyncCursor.execute
    calls = []

    async def counted(cursor, statement, *args, **kwargs):
        calls.append(" ".join(statement.split()))
        return await original(cursor, statement, *args, **kwargs)

    async with client_for(db) as client:
        await client.get(BASE + "/documents/absent", headers=headers)
        monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
        created = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert created.status_code == 202, created.text
        print("PUT new:", len(calls), json.dumps(calls))
        assert len(calls) <= 8
        calls.clear()
        status = await client.get(BASE + "/documents/report", headers=headers)
        assert status.status_code == 200
        print("GET status:", len(calls), json.dumps(calls))
        assert len(calls) == 2
        calls.clear()
        receipt = await client.get(BASE + "/receipts/" + created.json()["receipt"], headers=headers)
        assert receipt.status_code == 200
        print("GET receipt:", len(calls), json.dumps(calls))
        assert len(calls) == 2
        calls.clear()
        retried = await client.put(BASE + "/documents/report", headers=headers, json=body())
        assert retried.json() == created.json()
        print("PUT retry:", len(calls), json.dumps(calls))
        assert len(calls) <= 8


async def test_revoke_during_upload_rechecks_at_acceptance(db: Sandbox):
    headers = await credential(db)
    encoded = json.dumps(body()).encode()

    async def upload():
        yield encoded[:20]
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update access_tokens set revoked_at=systimestamp")
        yield encoded[20:]

    async with client_for(db) as client:
        denied = await client.put(
            BASE + "/documents/report",
            headers={**headers, "Content-Type": "application/json"},
            content=upload(),
        )
        assert denied.status_code == 401
    async with db.connection() as conn:
        assert (present(await one(conn, "select count(*) n from publish_documents")))["n"] == 0


async def test_concurrent_last_pending_slot(db: Sandbox):
    headers = await credential(db)
    async with client_for(db) as client:
        for n in range(3):
            assert (
                await client.put(BASE + f"/documents/key{n}", headers=headers, json=body())
            ).status_code == 202
        responses = await asyncio.gather(
            *(client.put(BASE + f"/documents/key{n}", headers=headers, json=body()) for n in (3, 4))
        )
        assert sorted(r.status_code for r in responses) == [202, 429]
