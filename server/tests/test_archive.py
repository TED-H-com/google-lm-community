"""Notebook archives against two real disposable Oracle schemas."""
# ruff: noqa: F811

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from archive_support import (
    FAST,
    data_tables,
    fake_profiles,
    fill_lived_in,
    run_worker,
    table_snapshot,
    target,  # noqa: F401 - fixture
    without_import_origins,
)
from conftest import Sandbox
from pydantic import SecretStr

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.archive.export import export_file
from glm.archive.restore import restore_file, verify_file
from glm.db.sql import execute, one, rows, transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest
from glm.llm.base import Delta, Final, Options, Turn
from glm.llm.fake import FakeModel
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import archive as store
from glm.store import chat, chunks, jobs, schedules, tokens

MOMENT = frozenset({"LOCKED_BY", "LEASE_UNTIL"})


async def test_restored_message_resolves_historical_citation(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote = "核准門檻為 46 分鐘。"
    revised_quote = "核准門檻為 64 分鐘。"
    prefix = "導言𠮷😀\n\n"
    original_text = prefix + quote
    revised_text = prefix + revised_quote
    start, end = len(prefix), len(original_text)
    assert (start, end) == (6, 18)
    assert len(prefix.encode("utf-16-le")) // 2 == 8

    class WitnessWriter(FakeModel):
        async def stream(
            self, system: str, turns: list[Turn], options: Options
        ) -> AsyncGenerator[Delta | Final, None]:
            if system.startswith(("Reply only with OK", "Plan a search", "Rewrite", "Title")):
                async for event in super().stream(system, turns, options):
                    yield event
                return
            data = json.loads(turns[-1].content)
            marker = next(p["marker"] for p in data["passages"] if quote in p["citation_target"])
            meta = {"evidence": "grounded", "quotes": [{"marker": marker, "quote": quote}]}
            output = f"The approval threshold is 46 minutes [{marker}].\n"
            output += "<glm-meta>" + json.dumps(meta, ensure_ascii=False) + "</glm-meta>"
            yield Delta(output)
            yield Final(output, "end_turn")

    async with db.connection() as conn, transaction(conn):
        created = await ingest.create(
            conn,
            SourceCreate(
                kind="note", title="Versioned approval threshold", media_type="text/markdown"
            ),
            original_text.encode(),
        )
        source_id = created["source"]["id"]
        thread = await chat.create_thread(conn)
    await run_worker(db.registry)
    profiles = fake_profiles(tmp_path)
    monkeypatch.setattr(profiles, "build", lambda _: WitnessWriter())
    answers = Answers(db.registry, profiles)
    prepared = await answers.prepare_exchange(
        db.slug,
        thread.id,
        MessageRequest(
            content="What is the approval threshold?", source_ids=[source_id], context_mode="full"
        ),
        auto_title=False,
    )
    saved = (await answers.answer(prepared)).assistant_message
    assert saved.status == "completed", saved.error
    assert len(saved.citations) == 1
    citation = saved.citations[0]
    assert (citation.source_id, citation.version) == (source_id, 1)
    assert (citation.char_start, citation.char_end, citation.quote) == (start, end, quote)

    async with db.connection() as conn, transaction(conn):
        await ingest.edit(conn, source_id, revised_text, None, "user:test")
    await run_worker(db.registry)

    path = tmp_path / "historical-citation.glma"
    assert (await export_file(db.registry, db.slug, path, settings=FAST))["verified"]
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"], result["verification"]

    async with target.connection() as conn:
        trace = await chat.get_trace(conn, saved.id)
    assert trace["citation_quote_attribution"] == [
        {
            "marker": citation.marker,
            "mode": "explicit",
            "spans": [{"start": start, "end": end, "unique_in_passage": True}],
        }
    ]

    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    api_root = f"/api/v1/notebooks/{target.slug}"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://not-local",
            headers={"Authorization": "Bearer test-owner"},
        ) as client:
            response = await client.get(f"{api_root}/threads/{thread.id}/messages")
            assert response.status_code == 200, response.text
            messages = response.json()["items"]
            original = next(m for m in messages if m["id"] == saved.id)
            assert original["citations"] == [citation.model_dump(mode="json")]
            anchor = original["citations"][0]
            source = f"{api_root}/sources/{anchor['source_id']}/content"
            coords = {"start": anchor["char_start"], "end": anchor["char_end"]}
            historical = await client.get(source, params={**coords, "version": anchor["version"]})
            current = await client.get(source, params=coords)
            assert historical.status_code == current.status_code == 200
            assert (historical.json()["version"], historical.json()["text"]) == (1, quote)
            assert (current.json()["version"], current.json()["text"]) == (2, revised_quote)
    finally:
        await app.state.token_usage.close()


async def test_lived_in_round_trip(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    facts = await fill_lived_in(db, tmp_path)
    async with db.connection() as source:
        names = await data_tables(source)
        baseline = {name: await table_snapshot(source, name) for name in names}
        before = {r["id"]: r for r in await rows(source, "select * from jobs")}
    path = tmp_path / "lived-in.glma"
    events: list[dict] = []
    exported = await export_file(db.registry, db.slug, path, settings=FAST, progress=events.append)
    # An archive remains self-contained when its origin is migrated after export.
    # A late dictionary read would compare the newer layout instead of the archived one.
    async with db.connection() as source:
        await execute(source, "alter table sources add archive_comparison_probe number")
    assert exported["verified"] and events[-1]["phase"] in ("tables", "verifying")
    manifest = verify_file(path)
    assert manifest["notebook"]["title"] == "測試 notebook"
    assert {m["version"] for m in manifest["migrations"]} >= {1, 10, 20, 30, 90}
    assert manifest["embedding_sets"][0]["provider"] == "fake"
    assert manifest["contents"]["CHUNKS"]["rows"] > 0
    print("export", {k: exported[k] for k in ("bytes", "rows", "seconds", "calls")})

    result = await restore_file(db.registry, "target", path, settings=FAST, with_credentials=True)
    print("restore", {k: result[k] for k in ("rows", "seconds", "calls", "search")})
    assert result["verification"]["ok"], result["verification"]
    assert result["search"]["text_index"] is True and result["search"]["vector_index"] is True
    assert result["moment"]["requeued_jobs"] == 1
    assert (await db.registry.probe("target", force=True)).state == "ready"

    # Every table equal row for row (independent reads, including LOBs and vectors).
    async with db.connection() as source, target.connection() as restored:
        assert names == await data_tables(restored)
        for name in names:
            if name in ("JOBS", "AUDIT_LOG"):
                continue
            actual = await table_snapshot(restored, name)
            if name == "NOTEBOOK":
                columns = (await store.dictionary(restored))[name].columns
                index = next(i for i, c in enumerate(columns) if c.name == "SETTINGS")
                actual = without_import_origins(actual, index)
            assert actual == baseline[name], name
        # Jobs: the same rows; only the job that was running at the snapshot changed.
        after = {r["id"]: r for r in await rows(restored, "select * from jobs")}
        assert before.keys() == after.keys()
        for job_id, row in before.items():
            if job_id == facts["running_job"]:
                assert row["state"] == "running" and after[job_id]["state"] == "queued"
                assert after[job_id]["locked_by"] is None and after[job_id]["lease_until"] is None
                assert after[job_id]["attempts"] == row["attempts"] - 1
            else:
                assert {k: v for k, v in after[job_id].items() if k.upper() not in MOMENT} == {
                    k: v for k, v in row.items() if k.upper() not in MOMENT
                }, job_id
        states = {r["state"] for r in after.values()}
        assert {"succeeded", "failed", "queued"} <= states
        # Audit: the history, plus one entry saying the notebook was restored.
        old = baseline["AUDIT_LOG"]
        new = await rows(restored, "select * from audit_log order by id")
        restored_entries = [r for r in new if r["action"] == "notebook.restored"]
        assert len(restored_entries) == 1 and len(new) == len(old) + 1
        detail = restored_entries[0]["detail"]
        assert detail["archive"]["file"] == "lived-in.glma" and detail["verified"] is True
        assert restored_entries[0]["actor"] == "user:cli"
        # A stored citation still resolves to the same text.
        for citation in facts["citations"]:
            assert (
                await chunks.read_range(
                    restored,
                    citation["source_id"],
                    citation["version"],
                    citation["char_start"],
                    citation["char_end"],
                )
                == citation["quote"]
            )
        # Both tokens still authenticate; the schedule is there.
        for secret in facts["tokens"]:
            assert await tokens.verify(restored, secret, record_use=False)
        assert any(s.name == "archive-test" for s in await schedules.list_schedules(restored))
        assert await one(restored, "select 1 n from archive_restore") is None

    # The same search returns the same passages in the same order with the same scores.
    for query in ("Solar panels", "資料庫保存科學證據", "😀𠮷"):
        for mode in ("hybrid", "vector", "text"):
            request = SearchRequest(query=query, mode=mode, k=10)
            left = await search(db.registry, db.slug, request)
            right = await search(db.registry, "target", request)
            assert [(h.chunk.id, h.score) for h in left.hits] == [
                (h.chunk.id, h.score) for h in right.hits
            ], (query, mode)

    # Joplin sync state survives: the same client credentials read the same bytes.
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://not-local"
    ) as http:
        for name, raw in facts["joplin_items"].items():
            response = await http.get(
                f"/dav/target/{name}", auth=httpx.BasicAuth(*facts["joplin_auth"])
            )
            assert response.status_code == 200 and response.content == raw
    await app.state.token_usage.close()

    # The queued ingestion runs and finishes in the restored notebook.
    await run_worker(db.registry)
    async with target.connection() as restored:
        job = await jobs.get(restored, facts["queued_job"])
        assert job is not None and job.state == "succeeded", job
        status = await one(
            restored, "select status from sources where id=:id", {"id": facts["queued_source"]}
        )
        assert status and status["status"] == "ready"


async def test_restore_refuses_content_and_replaces_with_confirmation(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import ConfirmationMismatch, NotEmpty
    from glm.dto import SourceCreate
    from glm.store import sources

    async with db.connection() as conn:
        await sources.create(conn, SourceCreate(kind="note", title="內容 content"))
        await conn.commit()
    path = tmp_path / "small.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    await restore_file(db.registry, "target", path, settings=FAST)
    with pytest.raises(NotEmpty, match="already holds content"):
        await restore_file(db.registry, "target", path, settings=FAST)
    with pytest.raises(ConfirmationMismatch):
        await restore_file(db.registry, "target", path, settings=FAST, replace=True, confirm="x")
    replaced = await restore_file(
        db.registry, "target", path, settings=FAST, replace=True, confirm="target"
    )
    assert replaced["verification"]["ok"]
    async with target.connection() as conn:
        entry = await one(
            conn,
            "select detail from audit_log where action='notebook.restored' order by id desc "
            "fetch first 1 rows only",
        )
        assert entry and entry["detail"]["replaced"]["title"] == "測試 notebook"


async def test_restore_refuses_user_schedule_in_otherwise_empty_target(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import ConfirmationMismatch, NotEmpty
    from glm.archive.restore import target_state
    from glm.dto import ScheduleSpec

    path = tmp_path / "schedule.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    async with target.connection() as conn:
        assert (await target_state(conn))["empty"]
        await schedules.upsert(conn, "owner-created", "keepalive", ScheduleSpec(daily_at="04:00"))
        await conn.commit()
        state = await target_state(conn)
        assert not state["empty"]
        assert any(item["table"] == "schedules" for item in state["content"])
        await conn.rollback()

    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://not-local"
    ) as http:
        response = await http.post(
            "/api/v1/notebooks/target/archive/restore",
            headers={"Authorization": "Bearer test-owner"},
            content=path.read_bytes(),
        )
        assert response.status_code == 409
        assert response.json()["code"] == "notebook_not_empty"
    await app.state.token_usage.close()

    with pytest.raises(NotEmpty, match="schedules"):
        await restore_file(db.registry, target.slug, path, settings=FAST)
    with pytest.raises(ConfirmationMismatch):
        await restore_file(db.registry, target.slug, path, settings=FAST, replace=True)
    async with target.connection() as conn:
        assert any(s.name == "owner-created" for s in await schedules.list_schedules(conn))


async def test_restore_counts_user_and_changed_seed_rows(db: Sandbox) -> None:
    from glm.archive.restore import target_state
    from glm.store import audit, ops

    async with db.connection() as conn:
        assert (await target_state(conn))["empty"]
        await jobs.enqueue(conn, "keepalive", created_by="user:test")
        state = await target_state(conn)
        assert {row["table"] for row in state["content"]} == {"jobs"}
        await conn.rollback()

        await audit.append(conn, "user:test", "test.action")
        state = await target_state(conn)
        assert {row["table"] for row in state["content"]} == {"audit_log"}
        await conn.rollback()

        for table, update in (
            ("schedules", "update schedules set enabled=0 where name='keepalive'"),
            ("notebook", "update notebook set description='changed'"),
            ("joplin_state", "update joplin_state set enabled=1"),
            ("learn_schedule_state", "update learn_schedule_state set paused=1"),
        ):
            await execute(conn, update)
            state = await target_state(conn)
            assert {row["table"] for row in state["content"]} == {table}
            await conn.rollback()

        await ops.heartbeat(conn, "worker:test")
        assert (await target_state(conn))["empty"]
        await conn.rollback()

        await execute(conn, "delete from archive_seed_rows where table_name='NOTEBOOK'")
        state = await target_state(conn)
        assert {row["table"] for row in state["content"]} == {"notebook"}
        await conn.rollback()

        await execute(conn, "create table zz_singleton (id number primary key check(id=1))")
        await execute(conn, "insert into zz_singleton values(1)")
        state = await target_state(conn)
        assert {row["table"] for row in state["content"]} == {"zz_singleton"}
        await execute(conn, "drop table zz_singleton purge")

        await execute(conn, "create table zz_excluded (id number primary key)")
        await execute(conn, "comment on table zz_excluded is 'glm:archive=exclude'")
        await execute(conn, "insert into zz_excluded values(1)")
        state = await target_state(conn)
        assert {row["table"] for row in state["content"]} == {"zz_excluded"}


async def test_preinitialized_schema_has_unknown_rows(raw_db: Sandbox) -> None:
    from glm.archive.restore import target_state
    from glm.db import migrations
    from glm.db.lifecycle import initialize

    async with raw_db.connection() as conn:
        await migrations.migrate(conn)
        await execute(
            conn,
            "update schedules set next_run_at=systimestamp+interval '6' hour "
            "where name='ingest.maintain'",
        )
        await conn.commit()
    await initialize(raw_db.registry, raw_db.slug, "Target", "fake")
    async with raw_db.connection() as conn:
        state = await target_state(conn)
        assert not state["empty"]
        assert "schedules" in {row["table"] for row in state["content"]}


async def test_restore_uses_verified_snapshot_when_input_is_replaced(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.dto import SourceCreate
    from glm.store import sources

    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="From the verified archive"))
    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Original target"))
    path = tmp_path / "original.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    replacement = tmp_path / "replacement.glma"
    replacement.write_bytes(b"not an archive")
    replaced = False

    def progress(event: dict) -> None:
        nonlocal replaced
        if (
            not replaced
            and event.get("phase") == "verifying"
            and event.get("bytes_done", 0) >= event.get("bytes_total", 1)
        ):
            replacement.replace(path)
            replaced = True

    result = await restore_file(
        db.registry,
        target.slug,
        path,
        settings=FAST,
        replace=True,
        confirm=target.slug,
        progress=progress,
    )
    assert replaced and result["verification"]["ok"]
    assert path.read_bytes() == b"not an archive"
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {
            "title": "From the verified archive"
        }
        entry = await one(conn, "select detail from audit_log where action='notebook.restored'")
        assert entry is not None and entry["detail"]["archive"]["file"] == "original.glma"


async def test_restore_rechecks_a_preverified_archive_before_replacing_target(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import UnsupportedArchive
    from glm.dto import SourceCreate
    from glm.store import sources

    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep this target"))
    path = tmp_path / "preverified.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    manifest = verify_file(path)
    path.write_bytes(b"not an archive")

    with pytest.raises(UnsupportedArchive):
        await restore_file(
            db.registry,
            target.slug,
            path,
            settings=FAST,
            replace=True,
            confirm=target.slug,
            archive=manifest,
        )
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {"title": "Keep this target"}
        assert await store.restore_mark(conn) is None


async def test_restore_snapshot_respects_spool_limit_and_releases_reservation(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import ArchiveTooLarge
    from glm.dto import SourceCreate
    from glm.store import sources

    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep this target"))
    path = tmp_path / "spool-limit.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    limit = 1024**2
    assert 0 < path.stat().st_size < limit
    spool = db.registry.settings.spool_dir
    spool.mkdir(parents=True)
    blocker = spool / "other-upload"
    blocker.write_bytes(b"x" * (limit - path.stat().st_size + 1))

    with pytest.raises(ArchiveTooLarge, match="spool limit"):
        await restore_file(
            db.registry,
            target.slug,
            path,
            settings=FAST.model_copy(update={"max_spool_bytes": limit}),
            replace=True,
            confirm=target.slug,
        )
    assert list(spool.iterdir()) == [blocker]
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {"title": "Keep this target"}
        assert await store.restore_mark(conn) is None


async def test_cancelled_export_and_restore_free_connections(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.export import export_stream
    from glm.archive.settings import ArchiveSettings

    await fill_lived_in(db, tmp_path)
    slow = ArchiveSettings(**{**FAST.model_dump(), "fetch_rows": 10})
    stream = export_stream(db.registry, db.slug, settings=slow)
    await anext(stream)
    task = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await stream.aclose()
    assert (await db.registry.pool(db.slug)).busy == 0
    path = tmp_path / "cancel.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)

    started = asyncio.Event()

    def progress(event: dict) -> None:
        if event.get("phase") == "loading" and event.get("tables_done", 0) >= 1:
            started.set()

    restoring = asyncio.ensure_future(
        restore_file(db.registry, "target", path, settings=FAST, progress=progress)
    )
    await asyncio.wait_for(started.wait(), 60)
    restoring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await restoring
    assert not list(db.registry.settings.spool_dir.glob(".restore-snapshot.*.partial"))
    assert (await db.registry.pool("target")).busy == 0
    # The interrupted target reports itself incomplete, and a second run finishes it.
    assert (await db.registry.probe("target", force=True)).state != "ready"
    result = await restore_file(db.registry, "target", path, settings=FAST, with_credentials=True)
    assert result["verification"]["ok"]
    assert (await db.registry.pool("target")).busy == 0


async def test_hostile_header_tables_rejected_before_mark_or_drop(  # noqa: F811
    db: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.container import ArchiveWriter
    from glm.archive.errors import ArchiveError
    from glm.db import migrations
    from glm.dto import SourceCreate
    from glm.embed import FakeEmbedder
    from glm.store import archive as archive_store
    from glm.store import sources

    async with db.connection() as conn:
        await sources.create(conn, SourceCreate(kind="note", title="不可遺失 Keep Me"))
        await conn.commit()

    mig_list = [
        {"version": m.version, "name": m.name, "checksum": m.checksum}
        for m in migrations.discover()
    ]

    def write_crafted(
        name: str,
        tables: list[dict],
        embedding_sets: list[dict] | None = None,
    ) -> Path:
        w = ArchiveWriter()
        w.header(
            {
                "format": "google-lm-notebook-archive",
                "format_version": 1,
                "created_at": "2026-11-10T00:00:00Z",
                "software": {"name": "google-lm", "version": "1.0.0"},
                "notebook": {"id": "01J00000000000000000000000", "title": "hostile"},
                "snapshot": {"scn": 1, "at": "2026-11-10T00:00:00Z"},
                "schema_version": max(m["version"] for m in mig_list),
                "migrations": mig_list,
                "embedding_sets": embedding_sets or [],
                "without_credentials": True,
                "tables": tables,
            }
        )
        for t in tables:
            if not t.get("omitted"):
                w.begin_table(t["name"], [c["kind"] for c in t["columns"]])
                w.end_table()
        w.finish({"finished_at": "2026-11-10T00:00:00Z", "rows": 0})
        p = tmp_path / f"{name}.glma"
        p.write_bytes(w.take())
        return p

    cases = [
        (
            "archive_restore_table",
            [
                {
                    "name": "ARCHIVE_RESTORE",
                    "role": "data",
                    "columns": [
                        {"name": "SINGLETON", "type": "NUMBER", "kind": "number", "nullable": False}
                    ],
                }
            ],
            None,
        ),
        (
            "schema_migrations_table",
            [
                {
                    "name": "SCHEMA_MIGRATIONS",
                    "role": "data",
                    "columns": [
                        {"name": "VERSION", "type": "NUMBER", "kind": "number", "nullable": False}
                    ],
                }
            ],
            None,
        ),
        (
            "duplicate_table",
            [
                {
                    "name": "SOURCES",
                    "role": "data",
                    "columns": [
                        {
                            "name": "NO_SUCH_COL",
                            "type": "VARCHAR2",
                            "kind": "text",
                            "nullable": False,
                        }
                    ],
                },
                {
                    "name": "SOURCES",
                    "role": "data",
                    "columns": [
                        {"name": "ID", "type": "VARCHAR2", "kind": "text", "nullable": False}
                    ],
                    "omitted": "skip",
                },
            ],
            None,
        ),
        (
            "unknown_column",
            [
                {
                    "name": "SOURCES",
                    "role": "data",
                    "columns": [
                        {
                            "name": "BOGUS_COLUMN",
                            "type": "VARCHAR2",
                            "kind": "text",
                            "nullable": False,
                        }
                    ],
                }
            ],
            None,
        ),
        (
            "bad_embedding_table_prefix",
            [
                {
                    "name": "EVIL_VEC_TABLE",
                    "role": "vectors",
                    "columns": [
                        {"name": "CHUNK_ID", "type": "VARCHAR2", "kind": "text", "nullable": False},
                        {
                            "name": "EMBEDDING",
                            "type": "VECTOR",
                            "kind": "vector",
                            "nullable": False,
                        },
                    ],
                }
            ],
            [
                {
                    "id": "01J00000000000000000000001",
                    "provider": "fake",
                    "model": FakeEmbedder.model,
                    "dims": 384,
                    "table_name": "EVIL_VEC_TABLE",
                    "active": True,
                }
            ],
        ),
    ]

    for label, tbls, emb in cases:
        bad_path = write_crafted(label, tbls, emb)
        with pytest.raises(ArchiveError):
            await restore_file(
                db.registry, db.slug, bad_path, replace=True, confirm=db.slug, settings=FAST
            )
        assert (await db.registry.probe(db.slug, force=True)).state == "ready", label
        async with db.connection() as conn:
            assert await archive_store.restore_mark(conn) is None, label
            kept = await one(conn, "select title from sources")
            assert kept is not None and kept["title"] == "不可遺失 Keep Me", label


@pytest.mark.oracle_exclusive
async def test_restore_refuses_quota_that_cannot_fit_rebuilt_schema(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    import os

    import oracledb
    from conftest import admin_args

    from glm.archive.errors import ArchiveTooLarge
    from glm.db.sql import identifier
    from glm.dto import SourceCreate
    from glm.store import blobs, sources

    async with db.connection() as conn, transaction(conn):
        await blobs.put(conn, os.urandom(8 * 1024**2), "application/octet-stream")
    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep this target"))
        tablespace = await one(conn, "select default_tablespace from user_users")
    assert tablespace is not None
    async with oracledb.connect_async(**admin_args()) as admin:
        await execute(
            admin,
            f"alter user {identifier(target.config.user)} quota 36M "
            f"on {identifier(tablespace['default_tablespace'])}",
        )

    path = tmp_path / "limited-quota.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    archive = verify_file(path)
    async with target.connection() as conn:
        available = await store.target_available_bytes(conn, 20)
    assert max(archive["file_bytes"], archive["inflated_bytes"]) < available

    with pytest.raises(ArchiveTooLarge, match="quota|space"):
        await restore_file(
            db.registry,
            target.slug,
            path,
            settings=FAST,
            replace=True,
            confirm=target.slug,
        )
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {"title": "Keep this target"}
        assert await store.restore_mark(conn) is None


@pytest.mark.oracle_exclusive
async def test_restore_quota_zero_missing_tight_and_unlimited(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    """Quota 0 or no row refuses before a drop; one byte under refuses; unlimited proceeds."""
    import uuid

    import oracledb
    from conftest import admin_args

    from glm.archive.errors import ArchiveTooLarge
    from glm.archive.restore import _estimated_restore_bytes
    from glm.db.sql import error_code, identifier
    from glm.dto import SourceCreate
    from glm.store import sources

    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Archived note"))
    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep this target"))
        original = await one(conn, "select default_tablespace from user_users")
    assert original is not None
    original_ts = str(original["default_tablespace"])
    path = tmp_path / "quota-cases.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    archive = verify_file(path, settings=FAST)
    required = _estimated_restore_bytes(archive, int(archive["file_bytes"]))
    user = identifier(target.config.user)
    names = ["GLMR_" + uuid.uuid4().hex[:12].upper() for _ in range(2)]
    created: list[str] = []

    async def _refresh() -> None:
        await target.registry.close()

    async def _switch(admin: oracledb.AsyncConnection, tablespace: str, quota: str | None) -> None:
        await execute(admin, f"alter user {user} default tablespace {identifier(tablespace)}")
        if quota is not None:
            await execute(admin, f"alter user {user} quota {quota} on {identifier(tablespace)}")
        await _refresh()

    async def _kept() -> None:
        async with target.connection() as conn:
            assert await one(conn, "select title from sources") == {"title": "Keep this target"}
            assert await store.restore_mark(conn) is None

    async def _refuse() -> None:
        with pytest.raises(ArchiveTooLarge):
            await restore_file(
                db.registry,
                target.slug,
                path,
                settings=FAST,
                replace=True,
                confirm=target.slug,
            )
        await _kept()

    try:
        async with oracledb.connect_async(**admin_args()) as admin:
            place = await one(
                admin,
                """select file_name from dba_data_files
                where tablespace_name=:ts and rownum=1""",
                {"ts": original_ts},
            )
            assert place is not None
            directory = str(place["file_name"]).rsplit("/", 1)[0]
            for name, size in ((names[0], "16m"), (names[1], "512m")):
                datafile = f"{directory}/{name}.dbf"
                if not datafile.startswith("/") or "'" in datafile:
                    raise RuntimeError("unexpected datafile path")
                await execute(
                    admin,
                    f"create tablespace {identifier(name)} datafile '{datafile}' size {size} "
                    "autoextend on next 128m maxsize 2048m",
                )
                created.append(name)
            try:
                await execute(admin, f"revoke unlimited tablespace from {user}")
            except oracledb.Error as exc:
                if error_code(exc) != 1952:
                    raise
            await _switch(admin, names[0], "unlimited")
        async with target.connection() as conn:
            await execute(conn, "create table e7_alloc (id number)")
            await execute(conn, "insert into e7_alloc values (1)")
            await conn.commit()
            allocated = await one(
                conn,
                """select max_bytes,bytes from user_ts_quotas
                where tablespace_name=(select default_tablespace from user_users)""",
            )
        assert allocated is not None and int(allocated["bytes"]) > 0
        async with oracledb.connect_async(**admin_args()) as admin:
            await _switch(admin, names[0], "0")
        async with target.connection() as conn:
            quota = await one(
                conn,
                """select max_bytes,bytes from user_ts_quotas
                where tablespace_name=(select default_tablespace from user_users)""",
            )
            privilege = await one(
                conn,
                "select privilege from session_privs where privilege='UNLIMITED TABLESPACE'",
            )
        assert quota is not None and int(quota["max_bytes"]) == 0 and int(quota["bytes"]) > 0
        assert privilege is None
        await _refuse()

        async with oracledb.connect_async(**admin_args()) as admin:
            await _switch(admin, names[1], None)
        async with target.connection() as conn:
            missing = await one(
                conn,
                """select max_bytes from user_ts_quotas
                where tablespace_name=(select default_tablespace from user_users)""",
            )
        assert missing is None
        await _refuse()

        async with oracledb.connect_async(**admin_args()) as admin:
            block = await one(
                admin,
                "select block_size from dba_tablespaces where tablespace_name=:ts",
                {"ts": names[1]},
            )
            assert block is not None
            quantum = int(block["block_size"])
            # A quota is stored as whole blocks, rounded up, so one byte under the
            # estimate cannot be kept. This is the closest positive cap still under it.
            wanted = ((required - 1) // quantum) * quantum
            assert wanted > 0
            await _switch(admin, names[1], str(wanted))
        async with target.connection() as conn:
            tight = await one(
                conn,
                """select max_bytes from user_ts_quotas
                where tablespace_name=(select default_tablespace from user_users)""",
            )
        assert tight is not None and 0 < int(tight["max_bytes"]) < required
        await _refuse()

        async with oracledb.connect_async(**admin_args()) as admin:
            await execute(admin, f"grant unlimited tablespace to {user}")
        await _refresh()
        await restore_file(
            db.registry,
            target.slug,
            path,
            settings=FAST,
            replace=True,
            confirm=target.slug,
        )
        async with target.connection() as conn:
            assert await one(conn, "select title from sources") == {"title": "Archived note"}
            assert await store.restore_mark(conn) is None
    finally:
        try:
            await target.registry.close()
            async with target.connection() as conn:
                # A text or vector index pins secondary objects, so the tablespace
                # cannot be dropped until those indexes are gone.
                indexes = await rows(
                    conn,
                    "select index_name from user_indexes where index_type in ('DOMAIN','VECTOR')",
                )
                for item in indexes:
                    await execute(conn, f"drop index {identifier(item['index_name'])}")
            async with oracledb.connect_async(**admin_args()) as admin:
                try:
                    await execute(admin, f"revoke unlimited tablespace from {user}")
                except oracledb.Error as exc:
                    if error_code(exc) != 1952:
                        raise
                await execute(
                    admin, f"alter user {user} default tablespace {identifier(original_ts)}"
                )
                await execute(
                    admin, f"alter user {user} quota unlimited on {identifier(original_ts)}"
                )
                for name in created:
                    await execute(
                        admin,
                        f"drop tablespace {identifier(name)} including contents and datafiles",
                    )
        finally:
            await target.registry.close()


async def test_restore_preflight_counts_storage_dropped_with_parent_tables(
    raw_db: Sandbox,
) -> None:
    import oracledb

    # This disposable schema has only the storage structures under test.
    async with oracledb.connect_async(**raw_db.config.connect_args()) as conn:
        await execute(
            conn,
            """create table test_iot (id number primary key, payload varchar2(4000))
            organization index pctthreshold 10 including id overflow""",
        )
        await execute(conn, "insert into test_iot values(1, rpad('a', 3500, 'a'))")
        await execute(conn, "create type test_items as table of varchar2(50)")
        await execute(
            conn,
            """create table test_parent (id number, items test_items)
            nested table items store as test_children""",
        )
        await execute(conn, "insert into test_parent values(1, test_items('value'))")
        # Quoted identifiers that drop_schema leaves alone still consume quota.
        await execute(conn, 'create table "Kept table" (id number)')
        await execute(conn, 'insert into "Kept table" values(1)')
        await conn.commit()
        retained = await store._retained_tablespace_bytes(conn)
        await store.drop_schema(conn, store.Calls())
        held = await one(
            conn,
            """select sum(bytes) b from user_segments
            where tablespace_name=(select default_tablespace from user_users)""",
        )
        assert held and held["b"] > 0
        assert retained == held["b"]


@pytest.mark.oracle_exclusive
async def test_restore_accepts_a_quota_that_fits_without_index_auxiliaries(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text index and an IVF index are not retained: a fitting quota restores.

    The number the preflight calls retained is the bytes still in the tablespace
    after ``drop_schema`` has run.
    """
    import uuid

    import oracledb
    from conftest import admin_args

    from glm.archive.restore import _estimated_restore_bytes
    from glm.db.sql import error_code, identifier
    from glm.dto import ChunkInput, SourceCreate
    from glm.embed import FakeEmbedder
    from glm.store import sources, vectors

    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Archived note"))
    path = tmp_path / "fits-with-indexes.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    archive = verify_file(path, settings=FAST)
    required = _estimated_restore_bytes(archive, int(archive["file_bytes"]))
    async with target.connection() as conn:
        original = await one(conn, "select default_tablespace from user_users")
    assert original is not None
    original_ts = str(original["default_tablespace"])
    user = identifier(target.config.user)
    tablespace = "GLMR_" + uuid.uuid4().hex[:12].upper()
    created = False

    async def _refresh() -> None:
        await target.registry.close()

    try:
        async with oracledb.connect_async(**admin_args()) as admin:
            place = await one(
                admin,
                """select file_name from dba_data_files
                where tablespace_name=:ts and rownum=1""",
                {"ts": original_ts},
            )
            assert place is not None
            directory = str(place["file_name"]).rsplit("/", 1)[0]
            datafile = f"{directory}/{tablespace}.dbf"
            if not datafile.startswith("/") or "'" in datafile:
                raise RuntimeError("unexpected datafile path")
            await execute(
                admin,
                f"create tablespace {identifier(tablespace)} datafile '{datafile}' size 512m "
                "autoextend on next 128m maxsize 2048m",
            )
            created = True
            try:
                await execute(admin, f"revoke unlimited tablespace from {user}")
            except oracledb.Error as exc:
                if error_code(exc) != 1952:
                    raise
            await execute(admin, f"alter user {user} default tablespace {identifier(tablespace)}")
            # A numeric row is what the later tight cap replaces. The first restore
            # has to see a quota above the estimate.
            await execute(admin, f"alter user {user} quota 2048m on {identifier(tablespace)}")
        await _refresh()
        async with target.connection() as conn:
            from glm.store import ops

            cap = await ops.tablespace_quota(conn)
            seen = await one(conn, "select default_tablespace from user_users")
        assert seen is not None and str(seen["default_tablespace"]) == tablespace
        assert cap is not None and cap > required
        await restore_file(
            db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
        )
        passages = [f"Passage number {i} about retained space." for i in range(40)]
        async with target.connection() as conn:
            active = await vectors.active(conn)
            async with transaction(conn):
                source = await sources.create(conn, SourceCreate(kind="note", title="indexed"))
                text = "\n".join(passages)
                offset = 0
                inputs = []
                for passage in passages:
                    inputs.append(
                        ChunkInput(
                            text_content=passage,
                            char_start=offset,
                            char_end=offset + len(passage),
                        )
                    )
                    offset += len(passage) + 1
                await sources.add_version(
                    conn,
                    source.id,
                    text,
                    inputs,
                    embeddings=await FakeEmbedder().embed_documents(passages),
                )
            await execute(
                conn,
                f"create vector index rev2_vec on {identifier(active.table_name)}(embedding) "
                "organization neighbor partitions distance cosine with target accuracy 90",
            )
            secondary = await one(conn, "select count(*) n from user_secondary_objects")
            vector_aux = await one(
                conn, "select count(*) n from user_tables where table_name like 'VECTOR$%'"
            )
        assert secondary is not None and int(secondary["n"]) > 0
        assert vector_aux is not None and int(vector_aux["n"]) > 0
        async with oracledb.connect_async(**admin_args()) as admin:
            block = await one(
                admin,
                "select block_size from dba_tablespaces where tablespace_name=:ts",
                {"ts": tablespace},
            )
            assert block is not None
            quantum = int(block["block_size"])
            # Above the estimate, and below it once auxiliary segments are counted as kept.
            wanted = ((required + 4 * 1024**2 + quantum - 1) // quantum) * quantum
            await execute(admin, f"alter user {user} quota {wanted} on {identifier(tablespace)}")
        await _refresh()
        async with target.connection() as conn:
            retained = await store._retained_tablespace_bytes(conn)
        held: dict[str, int] = {}
        original_drop = store.drop_schema

        async def _watch(conn, calls, beat=None):
            dropped = await original_drop(conn, calls, beat)
            row = await one(
                conn,
                """select nvl(sum(bytes),0) b from user_segments
                where tablespace_name=(select default_tablespace from user_users)""",
            )
            held["bytes"] = int((row or {}).get("b") or 0)
            return dropped

        monkeypatch.setattr(store, "drop_schema", _watch)
        restored = await restore_file(
            db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
        )
        assert restored["verification"]["ok"]
        async with target.connection() as conn:
            assert await one(conn, "select title from sources") == {"title": "Archived note"}
        assert held["bytes"] == retained
    finally:
        try:
            await target.registry.close()
            async with target.connection() as conn:
                indexes = await rows(
                    conn,
                    "select index_name from user_indexes where index_type in ('DOMAIN','VECTOR')",
                )
                for item in indexes:
                    await execute(conn, f"drop index {identifier(item['index_name'])}")
            async with oracledb.connect_async(**admin_args()) as admin:
                try:
                    await execute(admin, f"revoke unlimited tablespace from {user}")
                except oracledb.Error as exc:
                    if error_code(exc) != 1952:
                        raise
                await execute(
                    admin, f"alter user {user} default tablespace {identifier(original_ts)}"
                )
                await execute(
                    admin, f"alter user {user} quota unlimited on {identifier(original_ts)}"
                )
                if created:
                    await execute(
                        admin,
                        f"drop tablespace {identifier(tablespace)} "
                        "including contents and datafiles",
                    )
        finally:
            await target.registry.close()


async def test_restore_refuses_when_the_quota_cannot_be_read(
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    import oracledb

    from glm.archive.errors import ArchiveTooLarge
    from glm.db.sql import Connection
    from glm.dto import SourceCreate
    from glm.store import archive as archive_store
    from glm.store import ops as ops_store
    from glm.store import sources

    async with db.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Archived note"))
    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="Keep this target"))
    path = tmp_path / "unreadable-quota.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)
    real = archive_store.one

    async def unreadable(
        conn: Connection, sql: str, binds: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if "user_ts_quotas" in sql or "session_privs" in sql:
            raise oracledb.DatabaseError("quota view unavailable")
        return await real(conn, sql, binds)

    monkeypatch.setattr(archive_store, "one", unreadable)
    monkeypatch.setattr(ops_store, "one", unreadable)
    with pytest.raises(ArchiveTooLarge, match="could not be read") as exc:
        await restore_file(
            db.registry, target.slug, path, settings=FAST, replace=True, confirm=target.slug
        )
    assert "無法讀取資料庫配額" in str(exc.value)
    async with target.connection() as conn:
        assert await one(conn, "select title from sources") == {"title": "Keep this target"}
        assert await store.restore_mark(conn) is None


async def test_target_quota_and_spool_bounds_refused_before_mark_or_drop(  # noqa: F811
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.archive.errors import ArchiveError
    from glm.dto import SourceCreate
    from glm.store import archive as archive_store
    from glm.store import sources

    async with db.connection() as conn:
        await sources.create(conn, SourceCreate(kind="note", title="配額保護 Quota Protected"))
        await conn.commit()

    path = tmp_path / "quota.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)

    # Set target notebook's quota_gb tiny (e.g. 1 KiB) so the archive exceeds available space
    await db.registry.entries()
    orig_quota = db.registry._entries[db.slug].quota_gb
    db.registry._entries[db.slug].quota_gb = 1024 / (1024**3)
    try:
        with pytest.raises(ArchiveError, match="quota|room|space") as exc:
            await restore_file(
                db.registry, db.slug, path, replace=True, confirm=db.slug, settings=FAST
            )
        assert exc.value.code == "archive_too_large"
        async with db.connection() as conn:
            assert await archive_store.restore_mark(conn) is None
            kept = await one(conn, "select title from sources")
            assert kept is not None and kept["title"] == "配額保護 Quota Protected"
    finally:
        db.registry._entries[db.slug].quota_gb = orig_quota

    # Spool directory bound: if existing files in spool_dir + upload > max_spool_bytes, HTTP 413
    spool = tmp_path / "spool"
    spool.mkdir(exist_ok=True)
    (spool / "existing.bin").write_bytes(b"x" * 4000)
    db.registry.settings.spool_dir = spool
    db.registry.settings.owner_token = SecretStr("test-owner")
    monkeypatch.setenv("GLM_ARCHIVE_MAX_SPOOL_BYTES", str(1024 * 1024))
    (spool / "existing-big.bin").write_bytes(b"x" * (1024 * 1024 - 100))
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://not-local"
    ) as http:
        res = await http.post(
            f"/api/v1/notebooks/{db.slug}/archive/restore",
            headers={"Authorization": "Bearer test-owner"},
            content=path.read_bytes(),
        )
        assert res.status_code == 413
        assert res.json()["code"] == "archive_too_large"
    await app.state.token_usage.close()


async def test_search_terms_whole_words_order_cut_and_han_pairs(db: Sandbox) -> None:
    from glm.dto import SourceCreate, new_id
    from glm.store import sources

    word31 = "electroencephalographicallytest"
    assert len(word31) == 31

    # 1. Every example in F1, F2 order/limit, F3 cut passage, F4 Han pairs, and earlier cases.
    cases: list[tuple[str, bool, list[str]]] = [
        # F1 positive examples (punctuation stripped at both ends)
        ("(word)", False, ["word"]),
        ('"quoted,"', False, ["quoted"]),
        ("**bold**", False, ["bold"]),
        # F1 negative examples (internal/edge _, ', -, ., @, digits, non-ASCII Latin, markdown link)
        ("max_configuration_size", False, []),
        ("_private", False, []),
        ("shouldn't", False, []),
        ("e-mail", False, []),
        ("file.name", False, []),
        ("user@example.com", False, []),
        ("sha256", False, []),
        ("café", False, []),
        ("[label](http://example.com/path)", False, []),
        # F1 + F2 fallback on mixed Han + ASCII
        ("樹蔭connects", False, ["樹蔭"]),
        # Earlier cases (ULID, 31-letter word, stopwords only, emoji)
        ("01M7AMCHTJZZZZZZZZZZZZZZZZ", False, []),
        (
            "Note [1](/n/live/passage?source=01M7AMCHTJZZZZZZZZZZZZZZZZ&version=1)",
            False,
            ["note"],
        ),
        (word31, False, []),
        (f"{word31} canopy", False, ["canopy"]),
        ("therefore although because however through whether should almost", False, []),
        ("😀🌞🌳 🚀✨", False, []),
        ("😀🌞 𠮷", False, []),
        # F2 order (longest first, first-seen on ties, distinct) and limit of 3
        ("Alpha bravo alpha charlie delta echo", False, ["charlie", "alpha", "bravo"]),
        ("Alpha bravo charlie delta 樹蔭", False, ["charlie", "alpha", "bravo"]),
        ("Alpha bravo 樹蔭下休息", False, ["alpha", "bravo", "樹蔭"]),
        ("Canopy 😀🌞 𠮷野家", False, ["canopy", "𠮷野"]),
        # F3 cut passage whose last piece is the longest word
        ("alpha bravo microclimates", False, ["microclimates", "alpha", "bravo"]),
        ("alpha bravo microclimates", True, ["alpha", "bravo"]),
        # F4 four Han pairs
        ("樹蔭下休息", False, ["樹蔭"]),
        ("𠮷野家餐廳", False, ["𠮷野"]),
        ("野𠮷家餐廳", False, ["野𠮷"]),
        ("㐀㐁㐂㐃", False, ["㐀㐁"]),
    ]
    for text, cut, expected in cases:
        actual = store._search_terms(text, cut)
        assert actual == expected, (text, cut, actual, expected)

    # 2 & 5. Insert every passage that gives at least one term and check CONTAINS for each term.
    async with db.connection() as conn:
        src = await sources.create(conn, SourceCreate(kind="note", title="terms"))
        await execute(
            conn,
            "insert into source_versions (source_id,version,content_sha256,text_content) "
            "values (:s,1,:h,'x')",
            {"s": src.id, "h": "0" * 64},
        )
        inserted: list[tuple[str, str, list[str]]] = []
        for idx, (text, _cut, expected_terms) in enumerate(cases):
            if not expected_terms:
                continue
            cid = new_id()
            await execute(
                conn,
                """insert into chunks
                (id,source_id,version,ordinal,char_start,char_end,text_content)
                values (:id,:s,1,:i,0,:len,:t)""",
                {"id": cid, "s": src.id, "i": idx, "len": len(text), "t": text},
            )
            inserted.append((cid, text, expected_terms))
        await conn.commit()
        for cid, text, terms in inserted:
            for term in terms:
                hit = await one(
                    conn,
                    "select count(*) n from chunks where id=:id and contains(text_content,:q)>0",
                    {"id": cid, "q": "{" + term + "}"},
                )
                assert hit and int(hit["n"]) == 1, (cid, text, term)


async def test_search_checks_deterministic_later_sample_sync_and_broken_index(  # noqa: F811
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from glm.archive.errors import RestoreFailed
    from glm.dto import SourceCreate
    from glm.store import sources

    async with db.connection() as conn:
        src = await sources.create(conn, SourceCreate(kind="note", title="search-checks"))
        await execute(
            conn,
            "insert into source_versions (source_id,version,content_sha256,text_content) "
            "values (:s,1,:h,'x')",
            {"s": src.id, "h": "0" * 64},
        )
        # Insert out of ID order, plus a <4 char chunk that must be ignored.
        rows_to_insert = [
            ("01J00000000000000000000000", 0, "abc"),
            ("01J00000000000000000000004", 4, "fourth passage radiation"),
            ("01J00000000000000000000002", 2, "second passage pedestrian"),
            ("01J00000000000000000000001", 1, "first passage canopy"),
            ("01J00000000000000000000003", 3, "third passage microclimate"),
        ]
        for cid, idx, text in rows_to_insert:
            await execute(
                conn,
                """insert into chunks
                (id,source_id,version,ordinal,char_start,char_end,text_content)
                values (:id,:s,1,:i,0,:len,:t)""",
                {"id": cid, "s": src.id, "i": idx, "len": len(text), "t": text},
            )
        await conn.commit()

        # 1. Deterministic sample: same rows give the same terms, run after run.
        await store.create_vector_table(conn, "VEC_TEST", 4)
        for cid, val in (
            ("01J00000000000000000000003", "[1,0,0,0]"),
            ("01J00000000000000000000001", "[0,1,0,0]"),
            ("01J00000000000000000000002", "[0,0,1,0]"),
        ):
            await execute(
                conn,
                "insert into VEC_TEST (chunk_id,embedding) values (:id,to_vector(:v))",
                {"id": cid, "v": val},
            )
        await conn.commit()
        expected_tried = [{"id": "01J00000000000000000000001", "term": "passage"}]
        for _ in range(10):
            check = await store.search_checks(conn, "VEC_TEST")
            assert not conn.transaction_in_progress
            assert check["text_index"] is True
            assert check["vector_index"] is True
            assert check["text_term"] == "passage"
            assert check["text_tried"] == expected_tried
        await execute(conn, "drop table VEC_TEST purge")

        # 2. A later sample can pass the check when the first passage has no usable term.
        await execute(
            conn,
            "update chunks set text_content=:t where id='01J00000000000000000000001'",
            {
                "t": "01M7AMCHTJZZZZZZZZZZZZZZZZ therefore although sha256 café "
                "max_configuration_size shouldn't e-mail file.name user@example.com"
            },
        )
        await conn.commit()
        check_later = await store.search_checks(conn, None)
        assert not conn.transaction_in_progress
        assert check_later["text_index"] is True
        assert check_later["text_term"] == "pedestrian"
        assert check_later["text_tried"] == [
            {"id": "01J00000000000000000000002", "term": "pedestrian"}
        ]

        # 3. Passes when a sample's first term is not in the index but its second term is.
        await execute(
            conn,
            "update chunks set text_content=:t where id='01J00000000000000000000001'",
            {"t": "therefore canopy"},
        )
        await conn.commit()
        with monkeypatch.context() as mp:
            mp.setattr(store, "_STOPWORDS", store._STOPWORDS - {"therefore"})
            check_second = await store.search_checks(conn, None)
        assert not conn.transaction_in_progress
        assert check_second["text_index"] is True
        assert check_second["text_term"] == "canopy"
        assert check_second["text_tried"] == [
            {"id": "01J00000000000000000000001", "term": "therefore"},
            {"id": "01J00000000000000000000001", "term": "canopy"},
        ]

        # 4. 3000 Han characters, 3000 emoji, and a cut passage at 1000 chars.
        await execute(conn, "delete from chunks")
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,char_start,char_end,text_content)
            values ('01J00000000000000000000005',:s,1,0,0,3000,:t)""",
            {"s": src.id, "t": "樹蔭" * 1500},
        )
        await conn.commit()
        check_han3000 = await store.search_checks(conn, None)
        assert check_han3000["text_index"] is True
        assert check_han3000["text_term"] == "樹蔭"

        await execute(conn, "delete from chunks")
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,char_start,char_end,text_content)
            values ('01J00000000000000000000006',:s,1,0,0,3000,:t)""",
            {"s": src.id, "t": "😀" * 3000},
        )
        await conn.commit()
        check_emoji3000 = await store.search_checks(conn, None)
        assert check_emoji3000["text_index"] == "no searchable word in the sample passage"
        assert check_emoji3000["text_tried"] == []

        # Cut passage where the 1000-char prefix cuts a longer word at the end.
        prefix_990 = "canopy " + ("x " * 491) + " "
        assert len(prefix_990) == 990
        cut_passage = prefix_990 + "microclimates_and_more_text"
        await execute(conn, "delete from chunks")
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,char_start,char_end,text_content)
            values ('01J00000000000000000000007',:s,1,0,0,:len,:t)""",
            {"s": src.id, "len": len(cut_passage), "t": cut_passage},
        )
        await conn.commit()
        check_cut = await store.search_checks(conn, None)
        assert check_cut["text_index"] is True
        assert check_cut["text_term"] == "canopy"
        assert check_cut["text_tried"] == [{"id": "01J00000000000000000000007", "term": "canopy"}]

        # 5. Pending rows are synced when the index is on manual sync.
        await execute(
            conn, "alter index chunks_text_idx parameters('replace metadata sync (manual)')"
        )
        try:
            await execute(conn, "delete from chunks")
            await execute(
                conn,
                """insert into chunks
                (id,source_id,version,ordinal,char_start,char_end,text_content)
                values ('01J00000000000000000000010',:s,1,0,0,24,'manual sync verification')""",
                {"s": src.id},
            )
            await conn.commit()
            unsynced_hit = await one(
                conn,
                "select count(*) n from chunks where contains(text_content,'{verification}')>0",
            )
            assert unsynced_hit and int(unsynced_hit["n"]) == 0

            synced_check = await store.search_checks(conn, None)
            assert not conn.transaction_in_progress
            assert synced_check["text_index"] is True
            assert synced_check["text_term"] == "verification"
            synced_hit = await one(
                conn,
                "select count(*) n from chunks where contains(text_content,'{verification}')>0",
            )
            assert synced_hit and int(synced_hit["n"]) == 1
        finally:
            await execute(
                conn, "alter index chunks_text_idx parameters('replace metadata sync (on commit)')"
            )

        # 6. A broken index still fails, and the detail names the passage ids and terms tried.
        await execute(
            conn,
            """insert into chunks
            (id,source_id,version,ordinal,char_start,char_end,text_content)
            values ('01J00000000000000000000020',:s,1,1,0,22,'second sample taxonomy')""",
            {"s": src.id},
        )
        await conn.commit()
        path = tmp_path / "broken-idx.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)

    async with db.connection() as conn:
        await execute(conn, "delete from dr$chunks_text_idx$i")
        await conn.commit()
        broken = await store.search_checks(conn, None)
        assert not conn.transaction_in_progress
        assert broken["text_index"] is False
        assert len(broken["text_tried"]) == 6
        for expected_part in (
            "01J00000000000000000000010",
            "verification",
            "manual",
            "sync",
            "01J00000000000000000000020",
            "taxonomy",
            "second",
            "sample",
            "pending=0",
            "errors=0",
        ):
            assert expected_part in broken["detail"]

        orig_execute = store.execute

        async def fail_sync(c: object, sql: str, *a: object, **kw: object) -> int:
            if "sync_index" in sql:
                raise RuntimeError("DRG-50857: oracle text sync failed")
            return await orig_execute(c, sql, *a, **kw)  # type: ignore[arg-type]

        store.execute = fail_sync  # type: ignore[assignment]
        try:
            broken_sync = await store.search_checks(conn, None)
        finally:
            store.execute = orig_execute
        assert broken_sync["text_index"] is False
        assert broken_sync.get("text_sync_error") == "DRG-50857: oracle text sync failed"
        assert "sync_error=DRG-50857: oracle text sync failed" in broken_sync["detail"]

    # The restore logs diagnostics without returning them as error details.
    async def break_index(table_name: str, _done: int) -> None:
        if table_name == "CHUNKS":
            async with target.connection() as tconn:
                await execute(tconn, "delete from dr$chunks_text_idx$i")
                await tconn.commit()

    with pytest.raises(RestoreFailed) as exc_info:
        await restore_file(db.registry, "target", path, settings=FAST, after_table=break_index)
    detail = exc_info.value.detail
    assert "restore failed" in detail.lower()
    assert "After loading, the text_index could not find a known passage" in caplog.text
    for expected_part in (
        "01J00000000000000000000010",
        "verification",
        "manual",
        "sync",
        "01J00000000000000000000020",
        "taxonomy",
        "second",
        "sample",
        "pending=0",
        "errors=0",
    ):
        assert expected_part in caplog.text
