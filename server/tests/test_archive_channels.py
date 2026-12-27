"""Channel authorization in archives, against real notebook databases."""
# ruff: noqa: F811

import shutil
from pathlib import Path

import pytest
from archive_support import FAST, add_notebook, remove_notebook, target  # noqa: F401
from conftest import Sandbox

from glm.archive.export import export_file
from glm.archive.restore import restore_file, verify_file
from glm.channels.service import runtime
from glm.channels.types import Inbound
from glm.db import migrations
from glm.db.lifecycle import initialize
from glm.db.sql import execute, one, rows, transaction
from glm.dto import TokenCreate, new_id
from glm.jobs import scheduler
from glm.jobs.worker import Worker
from glm.store import channels, jobs, tokens


async def seed_access(db: Sandbox) -> str:
    async with db.connection() as conn, transaction(conn):
        binding = await channels.bind(
            conn, "test-account", "telegram", "existing-chat", role="writer"
        )
        pairing = await channels.pair_code(conn, "test-account", "writer")
        await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        event = Inbound(id="old-message", chat="existing-chat")
        await channels.accept(conn, binding, event, {"parts": ["saved reply"]})
        await channels.queue_delivery(
            conn, binding, "old-delivery", "saved reply", "reply", {"event": event.model_dump()}
        )
    return pairing.code


@pytest.mark.parametrize("grant", ["binding", "pairing"])
async def test_credential_free_export_cannot_restore_channel_access(
    db: Sandbox, target: Sandbox, tmp_path: Path, grant: str
) -> None:
    code = await seed_access(db)
    path = tmp_path / "without-access.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]

    async with target.connection() as conn, transaction(conn):
        if grant == "binding":
            active = await channels.bindings(conn, "test-account", "existing-chat")
            assert not active
        else:
            redeemed = await channels.redeem(
                conn, code, "test-account", "telegram", Inbound(id="pair", chat="new-chat")
            )
            assert redeemed is None
        assert await one(conn, "select count(*) n from access_tokens") == {"n": 0}
    manifest = verify_file(path)
    for name in ("CHANNEL_BINDINGS", "CHANNEL_PAIRINGS", "CHANNEL_INBOX", "CHANNEL_DELIVERIES"):
        assert manifest["contents"][name]["rows"] == 0


async def test_default_restore_omits_channel_access_from_older_archives(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    code = await seed_access(db)
    old_migrations = tmp_path / "old-migrations"
    shutil.copytree(migrations.default_directory(), old_migrations)
    for path in old_migrations.glob("048_*.sql"):
        path.unlink()
    async with db.connection() as conn:
        await execute(conn, "comment on table channel_bindings is ''")
        await execute(conn, "comment on table channel_pairings is ''")
        await execute(
            conn, "delete from schema_migration_steps where version=:version", {"version": 48}
        )
        await execute(conn, "delete from schema_migrations where version=:version", {"version": 48})
        await conn.commit()

    path = tmp_path / "old-with-access.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, migrations_dir=old_migrations)
    manifest = verify_file(path)
    assert manifest["contents"]["CHANNEL_BINDINGS"]["rows"] == 1
    assert manifest["contents"]["CHANNEL_PAIRINGS"]["rows"] == 1
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]
    async with target.connection() as conn, transaction(conn):
        active = await channels.bindings(conn, "test-account", "existing-chat")
        assert not active
        redeemed = await channels.redeem(
            conn, code, "test-account", "telegram", Inbound(id="pair", chat="new-chat")
        )
        assert redeemed is None
        assert await one(conn, "select count(*) n from access_tokens") == {"n": 0}
        assert await one(conn, "select count(*) n from channel_inbox") == {"n": 0}
        assert await one(conn, "select count(*) n from channel_deliveries") == {"n": 0}
    assert 48 in result["migrations_applied_after_load"]


async def test_explicit_credential_restore_keeps_channel_access(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    code = await seed_access(db)
    path = tmp_path / "with-access.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    result = await restore_file(
        db.registry, target.slug, path, settings=FAST, with_credentials=True
    )
    assert result["verification"]["ok"]
    async with target.connection() as conn, transaction(conn):
        active = await channels.bindings(conn, "test-account", "existing-chat")
        assert len(active) == 1 and active[0].role == "writer"
        redeemed = await channels.redeem(
            conn, code, "test-account", "telegram", Inbound(id="pair", chat="new-chat")
        )
        assert redeemed is not None and redeemed.role == "writer"
        assert await one(conn, "select count(*) n from access_tokens") == {"n": 1}
        kept = await one(
            conn,
            "select count(*) n from jobs where instr(kind,:prefix)=1",
            {"prefix": "channel."},
        )
        assert kept is not None and int(kept["n"]) >= 1


_CHANNEL_PREFIX = "channel."


async def test_credential_free_restore_does_not_run_channel_jobs(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy without credentials must not deselect another chat or crash channel jobs."""
    channels_file = tmp_path / "channels.toml"
    channels_file.write_text(
        '[accounts.hook]\nchannel="webhook"\nsecret="test-secret-value-12345"\nmode="webhook"\n'
    )
    models = tmp_path / "models.toml"
    models.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(channels_file))
    monkeypatch.setenv("GLM_MODELS_FILE", str(models))
    created: list[tuple[str, str]] = []
    try:
        source, source_name = await add_notebook(db, "source-e3", monkeypatch)
        created.append(("source-e3", source_name))
        await initialize(db.registry, "source-e3", "來源", "fake")
        kept, kept_name = await add_notebook(db, "kept-e3", monkeypatch)
        created.append(("kept-e3", kept_name))
        await initialize(db.registry, "kept-e3", "舊封存", "fake")

        async with db.connection() as conn, transaction(conn):
            await channels.bind(conn, "hook", "webhook", "chat-live", role="writer")
        async with source.connection() as conn, transaction(conn):
            binding = await channels.bind(conn, "hook", "webhook", "chat-live", role="writer")
            event = Inbound(id="msg-1", chat="chat-live", text="hello from the archived chat")
            record = await channels.accept(conn, binding, event)
            await channels.queue_delivery(
                conn, binding, "del-1", "saved reply", "reply", {"event": event.model_dump()}
            )
            await jobs.enqueue(
                conn,
                "channel.source_ready",
                {"binding_id": binding.id, "source_ids": [], "inbox_id": record["id"]},
                max_attempts=30,
                dedupe_key=f"channel.source_ready:{record['id']}",
            )
            queued = await one(
                conn,
                "select count(*) n from jobs where instr(kind,:prefix)=1",
                {"prefix": _CHANNEL_PREFIX},
            )
            total = await one(conn, "select count(*) n from jobs")
        assert queued is not None and total is not None and int(queued["n"]) >= 4

        path_free = tmp_path / "without-jobs.glma"
        path_full = tmp_path / "with-jobs.glma"
        await export_file(
            db.registry, "source-e3", path_free, settings=FAST, without_credentials=True
        )
        await export_file(db.registry, "source-e3", path_full, settings=FAST)
        free_rows = verify_file(path_free)["contents"]["JOBS"]["rows"]

        async with db.connection() as conn, transaction(conn):
            await execute(
                conn, "delete from jobs where instr(kind,:prefix)=1", {"prefix": _CHANNEL_PREFIX}
            )
        async with source.connection() as conn, transaction(conn):
            await execute(
                conn,
                "update channel_bindings set revoked_at=systimestamp,"
                "deselected_at=systimestamp where chat_id=:chat",
                {"chat": "chat-live"},
            )
            await execute(
                conn, "delete from jobs where instr(kind,:prefix)=1", {"prefix": _CHANNEL_PREFIX}
            )

        restored = await restore_file(db.registry, target.slug, path_free, settings=FAST)
        assert restored["verification"]["ok"]
        worker = Worker(db.registry)
        for _ in range(4):
            await worker.tick()
            await worker.drain()

        async with db.connection() as conn:
            live = await one(
                conn,
                "select deselected_at from channel_bindings where chat_id=:chat",
                {"chat": "chat-live"},
            )
        async with target.connection() as conn:
            broken = await rows(
                conn,
                """select kind, state, dbms_lob.substr(last_error,200,1) last_error
                from jobs where instr(kind,:prefix)=1 and last_error is not null""",
                {"prefix": _CHANNEL_PREFIX},
            )
        service = runtime(db.registry)
        service._bindings.clear()
        service._routes.clear()
        service._unavailable_chats.clear()
        reply = await service.receive(
            "hook", Inbound(id="live-after", chat="chat-live", text="still here")
        )
        assert live is not None and live["deselected_at"] is None, (live, reply, broken)
        assert reply.get("state") != "unavailable", (live, reply, broken)
        assert broken == [], (live, reply, broken)
        assert free_rows == int(total["n"]) - int(queued["n"])

        old = await restore_file(db.registry, "kept-e3", path_full, settings=FAST)
        assert old["verification"]["ok"]
        async with kept.connection() as conn:
            left = await one(
                conn,
                "select count(*) n from jobs where instr(kind,:prefix)=1",
                {"prefix": _CHANNEL_PREFIX},
            )
        assert left is not None and int(left["n"]) == 0
    finally:
        for slug, name in reversed(created):
            await remove_notebook(db, slug, name)


async def _tick_channel_reconcile(db: Sandbox) -> str:
    """Make the default schedule due once, and point one artifact at that job."""
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            """update schedules set next_run_at=systimestamp-interval '1' second
            where name='channel.reconcile'""",
        )
        assert await scheduler.tick(conn) == 1
        schedule = await one(
            conn, "select last_job_id from schedules where name='channel.reconcile'"
        )
        assert schedule is not None and schedule["last_job_id"]
        kept = await jobs.enqueue(conn, "noop")
        await execute(
            conn,
            """insert into artifacts (id,kind,title,language,parameters,job_id)
            values (:id,'report','kept','en',json('{}'),:job)""",
            {"id": new_id(), "job": kept.id},
        )
        await execute(
            conn,
            """insert into artifacts (id,kind,title,language,parameters,job_id)
            values (:id,'report','channel','en',json('{}'),:job)""",
            {"id": new_id(), "job": schedule["last_job_id"]},
        )
        return kept.id


async def _assert_job_refs_cleared_and_schedule_runs(book: Sandbox, kept_job: str) -> None:
    async with book.connection() as conn, transaction(conn):
        schedule = await one(
            conn, "select last_job_id from schedules where name='channel.reconcile'"
        )
        assert schedule is not None and schedule["last_job_id"] is None
        channel_jobs = await one(
            conn,
            "select count(*) n from jobs where instr(kind,:prefix)=1",
            {"prefix": _CHANNEL_PREFIX},
        )
        assert channel_jobs is not None and int(channel_jobs["n"]) == 0
        assert await one(conn, "select job_id from artifacts where title='kept'") == {
            "job_id": kept_job
        }
        assert await one(conn, "select job_id from artifacts where title='channel'") == {
            "job_id": None
        }
        await execute(
            conn,
            """update schedules set next_run_at=systimestamp-interval '1' second
            where name='channel.reconcile'""",
        )
        assert await scheduler.tick(conn) == 1
        again = await one(conn, "select last_job_id from schedules where name='channel.reconcile'")
        assert again is not None and again["last_job_id"]
        kind = await one(conn, "select kind from jobs where id=:id", {"id": again["last_job_id"]})
        assert kind == {"kind": "channel.reconcile"}


async def test_credential_free_export_restores_after_scheduler_tick(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """A due channel.reconcile job must not dangle from a credential-free archive."""
    kept_job = await _tick_channel_reconcile(db)
    path = tmp_path / "without-credentials.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    restored = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert restored["verification"]["ok"]
    await _assert_job_refs_cleared_and_schedule_runs(target, kept_job)


async def test_full_export_restores_without_credentials_after_scheduler_tick(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """Deleting channel jobs on restore must not leave schedules.last_job_id behind."""
    kept_job = await _tick_channel_reconcile(db)
    path = tmp_path / "with-jobs.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    restored = await restore_file(
        db.registry, target.slug, path, settings=FAST, with_credentials=False
    )
    assert restored["verification"]["ok"]
    await _assert_job_refs_cleared_and_schedule_runs(target, kept_job)
