"""Publisher identities and receipts survive the existing archive transport."""

import asyncio
import re
from pathlib import Path

import pytest
from archive_support import FAST, target  # noqa: F401
from conftest import Sandbox, present
from test_api_exposure import OWNER, client_for
from test_archive_schema import migration_dir
from test_publish import BASE, body, credential, finish

from glm.archive.errors import ArchiveDamaged, RestoreFailed, RestoreIncomplete
from glm.archive.export import export_file
from glm.archive.restore import clear_restore_mark, restore_file
from glm.db import migrations
from glm.db.sql import one, transaction
from glm.dto import TokenCreate, new_id
from glm.store import archive as archive_store
from glm.store import archive_fence, jobs, publish, publish_control, tokens


@pytest.mark.parametrize("credentials", [False, True])
async def test_publisher_archive(
    db: Sandbox,
    target: Sandbox,  # noqa: F811
    tmp_path: Path,
    credentials: bool,
):
    headers = await credential(db)
    secret = headers["Authorization"].removeprefix("Bearer ")
    async with client_for(db) as client:
        ready = (await client.put(BASE + "/documents/live", headers=headers, json=body())).json()
        sid = await finish(db, ready["receipt"])
        pending = (
            await client.put(BASE + "/documents/pending", headers=headers, json=body())
        ).json()
        retracted = (
            await client.put(BASE + "/documents/gone", headers=headers, json=body())
        ).json()
        deleted = await client.delete(BASE + "/documents/gone?expected_version=1", headers=headers)
        assert deleted.status_code == 200
    async with db.connection() as conn, transaction(conn):
        await publish_control.hold_source(conn, sid, "owner_modified", "user:owner")
        job = await jobs.claim(conn, "snapshot-worker", 60, kinds={"source.ingest"})
        assert job
    path = tmp_path / "publisher.glma"
    await export_file(
        db.registry, db.slug, path, settings=FAST, without_credentials=not credentials
    )
    result = await restore_file(
        db.registry,
        "target",
        path,
        settings=FAST,
        with_credentials=credentials,
    )
    assert result["verification"]["ok"]
    async with target.connection() as conn, transaction(conn):
        verified = await tokens.verify(conn, secret, record_use=False)
        assert bool(verified) == credentials
        rotated = await tokens.create(
            conn,
            TokenCreate(name="restored publisher", scopes=["ingest"], producer="curator"),
        )
        producer = rotated.record.producer_id
        assert (await publish.status(conn, producer, doc_key="live")).state == "blocked"
        assert (await publish.status(conn, producer, doc_key="gone")).state == "retracted"
        status = await publish.status(conn, producer, receipt=pending["receipt"])
        assert status.state == "queued"
        assert (present(await one(conn, "select count(*) n from publish_documents")))["n"] == 3
        assert (present(await one(conn, "select count(*) n from publish_receipts")))["n"] == 4
        assert (
            await publish.status(conn, producer, receipt=retracted["receipt"])
        ).state == "cancelled"


async def test_durable_restore_id_recorded_only_when_restore_completes(db: Sandbox, tmp_path: Path):
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) is None

    archive_1 = tmp_path / "one.glma"
    await export_file(db.registry, db.slug, archive_1, settings=FAST, without_credentials=True)
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) is None

    restored_1 = await restore_file(
        db.registry, db.slug, archive_1, settings=FAST, replace=True, confirm=db.slug
    )
    id_1 = restored_1["restore_id"]
    assert isinstance(id_1, str) and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", id_1)
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == id_1
        assert await archive_fence.restore_id(conn) == id_1

    archive_2 = tmp_path / "two.glma"
    await export_file(db.registry, db.slug, archive_2, settings=FAST, without_credentials=True)
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == id_1

    damaged = tmp_path / "damaged.glma"
    raw = bytearray(archive_2.read_bytes())
    raw[len(raw) // 2] ^= 0x10
    damaged.write_bytes(bytes(raw))
    with pytest.raises(ArchiveDamaged):
        await restore_file(
            db.registry, db.slug, damaged, settings=FAST, replace=True, confirm=db.slug
        )
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == id_1
        await archive_fence.close(conn)
        await archive_fence.reopen(conn)
        await conn.commit()
        assert await archive_fence.restore_id(conn) == id_1
        assert await archive_store.set_mark(
            conn,
            restore_id=new_id(),
            state="failed",
            phase="preparing",
            actor="user:test",
            archive={},
            target={"dropped": False},
        )
    db.registry.invalidate(db.slug)
    cleared = await clear_restore_mark(db.registry, db.slug, settings=FAST)
    assert cleared["cleared"] is True
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == id_1

    restored_2 = await restore_file(
        db.registry, db.slug, archive_2, settings=FAST, replace=True, confirm=db.slug
    )
    id_2 = restored_2["restore_id"]
    assert isinstance(id_2, str) and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", id_2)
    assert id_2 != id_1
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == id_2


async def test_producer_restore_id_null_before_restore_and_advances_per_completed_restore(
    db: Sandbox,
    tmp_path: Path,
):
    headers = await credential(db)

    # A database never restored answers restore_id: null; reading twice gives the same answer.
    async with client_for(db) as client:
        r0a = await client.get(f"{BASE}/producer", headers=headers)
        r0b = await client.get(f"{BASE}/producer", headers=headers)
    assert r0a.status_code == 200, r0a.text
    assert r0a.headers.get("cache-control") == "no-store"
    assert r0a.json() == {"name": "curator", "can_attest": False, "restore_id": None}
    assert r0b.json() == r0a.json()

    # Export an archive before any restore; exporting does not change restore_id.
    archive_before = tmp_path / "before.glma"
    await export_file(
        db.registry, db.slug, archive_before, settings=FAST, without_credentials=False
    )
    async with client_for(db) as client:
        r_after_export = await client.get(f"{BASE}/producer", headers=headers)
    assert r_after_export.json() == {"name": "curator", "can_attest": False, "restore_id": None}

    # First completed restore records a new ULID restore_id.
    restored_1 = await restore_file(
        db.registry,
        db.slug,
        archive_before,
        settings=FAST,
        replace=True,
        confirm=db.slug,
        with_credentials=True,
    )
    async with client_for(db) as client:
        r1a = await client.get(f"{BASE}/producer", headers=headers)
        r1b = await client.get(f"{BASE}/producer", headers=headers)
    assert r1a.status_code == 200, r1a.text
    info_1 = r1a.json()
    assert info_1["name"] == "curator"
    assert info_1["can_attest"] is False
    restore_id_1 = info_1["restore_id"]
    assert isinstance(restore_id_1, str)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", restore_id_1)
    assert restore_id_1 == restored_1["restore_id"]
    assert r1b.json() == info_1

    # Export an archive *after* the first restore (when restore_id_1 is current),
    # then restore that archive: the new restore_id must be a fresh ULID != restore_id_1.
    archive_after_first = tmp_path / "after_first.glma"
    await export_file(
        db.registry, db.slug, archive_after_first, settings=FAST, without_credentials=False
    )
    async with client_for(db) as client:
        still_1 = await client.get(f"{BASE}/producer", headers=headers)
    assert still_1.json()["restore_id"] == restore_id_1

    restored_2 = await restore_file(
        db.registry,
        db.slug,
        archive_after_first,
        settings=FAST,
        replace=True,
        confirm=db.slug,
        with_credentials=True,
    )
    async with client_for(db) as client:
        r2a = await client.get(f"{BASE}/producer", headers=headers)
        r2b = await client.get(f"{BASE}/producer", headers=headers)
    assert r2a.status_code == 200, r2a.text
    info_2 = r2a.json()
    restore_id_2 = info_2["restore_id"]
    assert isinstance(restore_id_2, str)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", restore_id_2)
    assert restore_id_2 == restored_2["restore_id"]
    assert restore_id_2 != restore_id_1
    assert r2b.json() == info_2


async def test_producer_restore_id_unchanged_by_failed_or_cancelled_restore_or_clear_mark(
    db: Sandbox,
    tmp_path: Path,
):
    headers = await credential(db)
    good_archive = tmp_path / "good.glma"
    await export_file(db.registry, db.slug, good_archive, settings=FAST, without_credentials=False)

    damaged_archive = tmp_path / "damaged.glma"
    raw = bytearray(good_archive.read_bytes())
    raw[len(raw) // 2] ^= 0x10
    damaged_archive.write_bytes(bytes(raw))

    # 1. Failed restore on a never-restored notebook leaves restore_id as None.
    with pytest.raises(ArchiveDamaged):
        await restore_file(
            db.registry, db.slug, damaged_archive, settings=FAST, replace=True, confirm=db.slug
        )
    async with client_for(db) as client:
        r_after_fail_0 = await client.get(f"{BASE}/producer", headers=headers)
    assert r_after_fail_0.status_code == 200
    assert r_after_fail_0.json()["restore_id"] is None

    # 2. Complete a valid restore so restore_id becomes restore_id_1.
    restored_1 = await restore_file(
        db.registry,
        db.slug,
        good_archive,
        settings=FAST,
        replace=True,
        confirm=db.slug,
        with_credentials=True,
    )
    restore_id_1 = restored_1["restore_id"]
    async with client_for(db) as client:
        assert (await client.get(f"{BASE}/producer", headers=headers)).json()[
            "restore_id"
        ] == restore_id_1

    # 3. A restore that fails before drop (corrupt archive) leaves restore_id as restore_id_1.
    with pytest.raises(ArchiveDamaged):
        await restore_file(
            db.registry, db.slug, damaged_archive, settings=FAST, replace=True, confirm=db.slug
        )
    async with client_for(db) as client:
        assert (await client.get(f"{BASE}/producer", headers=headers)).json()[
            "restore_id"
        ] == restore_id_1

    # 4. Reopening the archive fence directly does not change restore_id.
    async with db.connection() as conn, transaction(conn):
        await archive_fence.close(conn)
        await archive_fence.reopen(conn)
    async with client_for(db) as client:
        assert (await client.get(f"{BASE}/producer", headers=headers)).json()[
            "restore_id"
        ] == restore_id_1

    # 5. A cancelled restore (and clearing the intact restore mark) leaves
    # restore_id as restore_id_1.
    def cancel_on_preparing(event: dict[str, object]) -> None:
        if event.get("phase") == "preparing":
            raise asyncio.CancelledError("simulated cancellation during preparing")

    with pytest.raises(asyncio.CancelledError):
        await restore_file(
            db.registry,
            db.slug,
            good_archive,
            settings=FAST,
            replace=True,
            confirm=db.slug,
            progress=cancel_on_preparing,
        )

    # Clear the restore mark left by the interrupted preparing phase.
    cleared = await clear_restore_mark(db.registry, db.slug, settings=FAST)
    assert cleared["cleared"] is True

    async with client_for(db) as client:
        r_after_clear = await client.get(f"{BASE}/producer", headers=headers)
    assert r_after_clear.status_code == 200
    assert r_after_clear.json() == {
        "name": "curator",
        "can_attest": False,
        "restore_id": restore_id_1,
    }

    # 6. A restore that fails mid-load (after drop_schema and after NOTEBOOK + PUBLISH_PRODUCERS
    # are loaded) leaves the durable restore_id in archive_fence unchanged, even though the
    # restore mark is failed and the fence is closed until a completed restore finishes.
    def fail_after_producers(table: str, _done: int) -> None:
        if table == "PUBLISH_PRODUCERS":
            raise RuntimeError("simulated mid-load failure after PUBLISH_PRODUCERS")

    with pytest.raises(RestoreFailed):
        await restore_file(
            db.registry,
            db.slug,
            good_archive,
            settings=FAST,
            replace=True,
            confirm=db.slug,
            after_table=fail_after_producers,
        )

    async with db.connection() as conn:
        info_during_failed_drop = await publish.producer_info(
            conn,
            present(await one(conn, "select id from publish_producers where name='curator'"))["id"],
        )
    assert info_during_failed_drop["restore_id"] == restore_id_1
    with pytest.raises(RestoreIncomplete):
        await clear_restore_mark(db.registry, db.slug, settings=FAST)


async def test_producer_restore_id_advances_when_clear_restore_mark_finishes_loaded_restore(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = await credential(db)
    archive = tmp_path / "archive.glma"
    await export_file(db.registry, db.slug, archive, settings=FAST, without_credentials=False)

    restored_1 = await restore_file(
        db.registry,
        db.slug,
        archive,
        settings=FAST,
        replace=True,
        confirm=db.slug,
        with_credentials=True,
    )
    id_1 = restored_1["restore_id"]
    async with client_for(db) as client:
        r1 = await client.get(f"{BASE}/producer", headers=headers)
    assert r1.status_code == 200
    assert r1.json()["restore_id"] == id_1

    directory = migration_dir(
        tmp_path,
        "future",
        {"999_test_forward.sql": "create table archive_test_forward (id number)"},
    )
    async with db.connection() as conn:
        assert await migrations.migrate(conn, directory) == [999]

    real_migrate = migrations.migrate

    async def fail_after_forward_migration(conn, mig_dir=None, *, versions=None) -> list[int]:
        applied = await real_migrate(conn, mig_dir, versions=versions)
        if versions is None:
            raise RuntimeError("simulated failure after forward migration committed")
        return applied

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "migrate", fail_after_forward_migration)
        with pytest.raises(RestoreFailed):
            await restore_file(
                db.registry,
                db.slug,
                archive,
                settings=FAST,
                replace=True,
                confirm=db.slug,
                with_credentials=True,
                migrations_dir=directory,
            )

    async with db.connection() as conn:
        mark = present(await archive_store.restore_mark(conn))
        fence_row = present(
            await one(conn, "select restore_id, closed from archive_fence where singleton=1")
        )
    assert mark["state"] == "failed"
    assert mark["phase"] == "migrating"
    assert mark["restore_id"] != id_1
    assert fence_row == {"restore_id": id_1, "closed": 1}

    async with client_for(db) as client:
        put_before = await client.put(
            f"{BASE}/documents/during-restore", headers=headers, json=body()
        )
    assert put_before.status_code == 401

    cleared = await clear_restore_mark(
        db.registry, db.slug, settings=FAST, migrations_dir=directory
    )
    assert cleared["cleared"] is True

    async with client_for(db) as client:
        r2 = await client.get(f"{BASE}/producer", headers=headers)
        put_after = await client.put(f"{BASE}/documents/after-clear", headers=headers, json=body())
    assert r2.status_code == 200
    info_2 = r2.json()
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", str(info_2["restore_id"]))
    assert info_2["restore_id"] != id_1
    assert info_2["restore_id"] == mark["restore_id"]
    assert put_after.status_code == 202
    async with db.connection() as conn:
        assert await archive_fence.restore_id(conn) == mark["restore_id"]


async def test_producer_restore_id_token_rules_and_refusals(db: Sandbox):
    headers = await credential(db)
    async with db.connection() as conn, transaction(conn):
        writer = await tokens.create(conn, TokenCreate(name="writer", scopes=["read", "write"]))
        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        revoked_tok = await tokens.create(
            conn, TokenCreate(name="revoked", scopes=["ingest"], producer="other-prod")
        )
        await tokens.revoke(conn, revoked_tok.record.id)
    writer_headers = {"Authorization": f"Bearer {writer.token}"}
    reader_headers = {"Authorization": f"Bearer {reader.token}"}
    revoked_headers = {"Authorization": f"Bearer {revoked_tok.token}"}

    async with client_for(db) as client:
        # Valid publisher token gets 200 with name, can_attest, restore_id.
        ok = await client.get(f"{BASE}/producer", headers=headers)
        assert ok.status_code == 200
        assert ok.json() == {"name": "curator", "can_attest": False, "restore_id": None}

        # Missing Authorization header -> 401 unauthorized.
        no_auth = await client.get(f"{BASE}/producer")
        assert no_auth.status_code == 401
        assert no_auth.json()["code"] == "unauthorized"

        # Owner, write, read, and revoked publisher tokens -> 401 unauthorized.
        for bad_hdr in (OWNER, writer_headers, reader_headers, revoked_headers):
            unauth = await client.get(f"{BASE}/producer", headers=bad_hdr)
            assert unauth.status_code == 401
            assert unauth.json()["code"] == "unauthorized"

        # Wrong notebook slug with this notebook's publisher token -> 401 unauthorized.
        wrong_nb = await client.get("/api/v1/notebooks/other/publish/producer", headers=headers)
        assert wrong_nb.status_code == 401
        assert wrong_nb.json()["code"] == "unauthorized"

        # Disallowed HTTP methods on /publish/producer -> 403 insufficient_scope from PublisherGate.
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            bad_method = await client.request(method, f"{BASE}/producer", headers=headers)
            assert bad_method.status_code == 403
            assert bad_method.json()["code"] == "insufficient_scope"
