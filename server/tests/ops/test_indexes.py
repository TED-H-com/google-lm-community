"""Every feature's foreign keys must have leading-column indexes on Oracle."""

import json
import time

import pytest
from conftest import Sandbox

from glm.db import migrations
from glm.db.sql import execute, identifier, one, rows
from glm.evaluate.build import build
from glm.evaluate.dataset import Dataset
from glm.store.ops_indexes import unindexed_foreign_keys


async def test_foreign_keys_have_indexes(db: Sandbox) -> None:
    async with db.connection() as conn:
        missing = await unindexed_foreign_keys(conn)
    assert not missing, missing


@pytest.mark.measure
async def test_evaluation_index_measurement(db: Sandbox) -> None:
    # Recreate the pre-094 state on this owned schema, then exercise the additive migration
    # on the full evaluation corpus. The identical command works before 094 exists too.
    async with db.connection() as conn:
        for item in await rows(
            conn, "select index_name from user_indexes where index_name like 'OPS_FK_%'"
        ):
            await execute(conn, f"drop index {identifier(item['index_name'])}")
        await execute(conn, "delete from schema_migrations where version=94")
        await execute(conn, "delete from schema_migration_steps where version=94")
        await conn.commit()
    # The worker readiness probe needs the migration journal during corpus ingestion.
    # Build first against the old dictionary; only suppress 094 discovery for this registry
    # by recording its journal entry, without creating the indexes.
    migration = next((m for m in migrations.discover() if m.version == 94), None)
    if migration:
        async with db.connection() as conn:
            await execute(
                conn,
                "insert into schema_migrations(version,name,checksum) values(94,:n,:c)",
                {"n": migration.name, "c": migration.checksum},
            )
            await conn.commit()
    # Same budgets as the evaluation build: a minute per call, and a lease the
    # heartbeat can still renew. The test registry's 15s call and 3s lease expire under load.
    db.registry.settings.query_timeout = 60
    db.registry.settings.probe_timeout = 60
    db.registry.settings.lease_seconds = 120
    db.registry.invalidate(db.slug)
    built = await build(db.registry, db.slug, Dataset())
    async with db.connection() as conn:
        await execute(conn, "delete from schema_migrations where version=94")
        await conn.commit()
        missing = await unindexed_foreign_keys(conn)
        before = await one(conn, "select sum(bytes) bytes from user_segments")
        started = time.perf_counter()
        applied = await migrations.migrate(conn, versions={94})
        seconds = time.perf_counter() - started
        segments = await rows(
            conn,
            "select segment_name,bytes from user_segments where segment_name like 'OPS_FK_%' "
            "order by segment_name",
        )
        after = await unindexed_foreign_keys(conn)
        print(
            "FK_MEASUREMENT",
            json.dumps(
                {
                    "build": {k: built[k] for k in ("documents", "fingerprint", "elapsed_seconds")},
                    "missing_before": missing,
                    "applied": applied,
                    "seconds": seconds,
                    "notebook_bytes_before": before,
                    "index_bytes": sum(r["bytes"] for r in segments),
                    "segments": segments,
                    "missing_after": after,
                }
            ),
            flush=True,
        )


async def test_foreign_key_audit_requires_leading_columns(db: Sandbox) -> None:
    async with db.connection() as conn:
        await execute(conn, "create table ops_parent (a number, b number, primary key(a,b))")
        await execute(
            conn,
            "create table ops_child (a number, b number, payload number, "
            "constraint ops_child_fk foreign key(a,b) references ops_parent(a,b))",
        )
        await execute(conn, "create index ops_wrong on ops_child(payload,a,b)")
        assert any(
            r["constraint_name"] == "OPS_CHILD_FK" for r in await unindexed_foreign_keys(conn)
        )
        await execute(conn, "create index ops_right on ops_child(a,b,payload)")
        assert not any(
            r["constraint_name"] == "OPS_CHILD_FK" for r in await unindexed_foreign_keys(conn)
        )
