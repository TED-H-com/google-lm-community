"""Interrupted restores (injected failure and a killed process) and consistency under writes."""
# ruff: noqa: F811

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import httpx
import pytest
from archive_support import (
    FAST,
    target,  # noqa: F401 - fixture
)
from conftest import Sandbox
from pydantic import SecretStr

from glm.api.app import create_app
from glm.archive.errors import RestoreFailed
from glm.archive.export import export_file
from glm.archive.restore import restore_file, verify_file
from glm.archive.settings import ArchiveSettings
from glm.db.sql import one, rows, transaction
from glm.dto import ChunkInput, SourceCreate
from glm.embed import FakeEmbedder
from glm.store import sources


async def seed_passages(db: Sandbox, documents: int, per_document: int, tag: str = "") -> int:
    embedder = FakeEmbedder()
    total = 0
    for document in range(documents):
        parts = [
            f"段落 {tag}{document}-{index} passage text 😀𠮷 about evidence number {index}. "
            for index in range(per_document)
        ]
        text = "".join(parts)
        chunk_list, start = [], 0
        for part in parts:
            chunk_list.append(
                ChunkInput(text_content=part, char_start=start, char_end=start + len(part))
            )
            start += len(part)
        vectors = await embedder.embed_documents(parts)
        async with db.connection() as conn, transaction(conn):
            source = await sources.create(
                conn, SourceCreate(kind="note", title=f"Document {tag}{document} 文件")
            )
            await sources.add_version(conn, source.id, text, chunk_list, embeddings=vectors)
        total += per_document
    return total


async def api_client(db: Sandbox) -> tuple[httpx.AsyncClient, object]:
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://not-local",
        headers={"Authorization": "Bearer test-owner"},
    )
    return http, app


async def test_injected_failure_leaves_incomplete_then_second_run_finishes(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    await seed_passages(db, 3, 20)
    path = tmp_path / "interrupted.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)

    def stop_after_second(table: str, done: int) -> None:
        if done == 2:
            raise RuntimeError(f"injected failure after {table}")

    with pytest.raises(RestoreFailed, match="stopped"):
        await restore_file(
            db.registry, "target", path, settings=FAST, after_table=stop_after_second
        )
    assert (await db.registry.probe("target", force=True)).state != "ready"
    http, app = await api_client(db)
    try:
        refused = await http.get("/api/v1/notebooks/target/sources")
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "restore_incomplete"
        assert "did not finish" in refused.json()["detail"]
        state = (await http.get("/api/v1/notebooks/target/archive/restore")).json()
        assert state["notebook"]["state"] == "restoring"
        assert state["restore"]["state"] == "incomplete"
        assert "stopped before it finished" in state["restore"]["error"]["detail"]
        result = await restore_file(db.registry, "target", path, settings=FAST)
        assert result["verification"]["ok"]
        assert (await http.get("/api/v1/notebooks/target/sources")).status_code == 200
        restored_state = (await http.get("/api/v1/notebooks/target/archive/restore")).json()
        assert restored_state["restore"] is None
    finally:
        await http.aclose()
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_archive_error_reports_incomplete_target_and_retry(
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import VerificationFailed
    from glm.store import archive as archive_store

    path = tmp_path / "archive-error.glma"
    await export_file(db.registry, db.slug, path, settings=FAST, without_credentials=True)

    def fail_after_table(_table: str, _done: int) -> None:
        raise VerificationFailed("injected archive failure")

    with pytest.raises(VerificationFailed, match="marked incomplete; run the same import"):
        await restore_file(
            db.registry, target.slug, path, settings=FAST, after_table=fail_after_table
        )
    async with target.connection() as conn:
        mark = await archive_store.restore_mark(conn)
        assert mark is not None and mark["state"] == "failed"
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"]


def glm_command() -> str:
    return str(Path(sys.executable).with_name("glm"))


async def test_killed_restore_process(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    await seed_passages(db, 4, 300)
    path = tmp_path / "killed.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    env = {
        **os.environ,
        "GLM_DATABASES_FILE": str(db.path),
        "GLM_ARCHIVE_SETTLE_SECONDS": "0",
        "GLM_ARCHIVE_BATCH_ROWS": "10",
    }
    process = await asyncio.create_subprocess_exec(
        glm_command(),
        "archive",
        "import",
        str(path),
        "--into",
        "target",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stderr is not None
    seen: list[str] = []
    try:
        while True:
            line = (await asyncio.wait_for(process.stderr.readline(), 120)).decode()
            assert line, f"import ended early: {seen}"
            seen.append(line)
            if "loading" in line and " 2/" in line:
                break
        process.send_signal(signal.SIGKILL)
        await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == -signal.SIGKILL
    # The target reports itself incomplete, through the CLI and readiness.
    status = await asyncio.create_subprocess_exec(
        glm_command(),
        "archive",
        "status",
        "target",
        "--json",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await status.communicate()
    assert status.returncode == 4, err.decode()
    assert json.loads(out)["restore"]["phase"] == "loading"
    assert (await db.registry.probe("target", force=True)).state != "ready"
    # A second run (once the dead run's heartbeat is stale) starts over and verifies.
    result = await restore_file(db.registry, "target", path, settings=FAST)
    assert result["verification"]["ok"]
    assert (await db.registry.probe("target", force=True)).state == "ready"


async def test_consistent_snapshot_while_writing(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    await seed_passages(db, 10, 100, "base")
    stop = asyncio.Event()
    written = 0

    async def writer() -> None:
        nonlocal written
        while not stop.is_set():
            written += await seed_passages(db, 1, 25, f"live{written}-")
            await asyncio.sleep(0)

    task = asyncio.create_task(writer())
    await asyncio.sleep(0.5)
    slow = ArchiveSettings(**{**FAST.model_dump(), "fetch_rows": 20})
    path = tmp_path / "busy.glma"
    try:
        exported = await export_file(db.registry, db.slug, path, settings=slow)
    finally:
        stop.set()
        await task
    scn = exported["snapshot"]["scn"]
    manifest = verify_file(path)
    async with db.connection() as conn:
        at_snapshot = await one(conn, f"select count(*) n from chunks as of scn {scn}")
        now = await one(conn, "select count(*) n from chunks")
    assert written > 0 and now and at_snapshot and now["n"] > at_snapshot["n"]
    assert manifest["contents"]["CHUNKS"]["rows"] == at_snapshot["n"]
    result = await restore_file(db.registry, "target", path, settings=FAST)
    assert result["verification"]["ok"]
    async with target.connection() as conn:
        orphans = await one(
            conn,
            """select count(*) n from chunks c where not exists (select 1 from source_versions v
            where v.source_id=c.source_id and v.version=c.version)""",
        )
        unversioned = await one(
            conn,
            """select count(*) n from sources s where s.current_version is not null
            and not exists (select 1 from source_versions v where v.source_id=s.id
            and v.version=s.current_version)""",
        )
        active = await one(conn, "select table_name from embedding_sets where is_active=1")
        assert active is not None
        table = active["table_name"]
        missing = await one(
            conn,
            f"""select count(*) n from chunks c where not exists
            (select 1 from {table} v where v.chunk_id=c.id)""",
        )
        assert orphans == {"n": 0} and unversioned == {"n": 0} and missing == {"n": 0}
        counted = await rows(conn, "select count(*) n from chunks")
        assert counted[0]["n"] == at_snapshot["n"]


async def test_archive_gate_credentials_and_caching(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import glm.store.archive as archive_store

    await seed_passages(db, 2, 10)
    path = tmp_path / "gate.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)

    def stop_early(table: str, done: int) -> None:
        if done == 1:
            raise RuntimeError(f"stop after {table}")

    with pytest.raises(RestoreFailed):
        await restore_file(db.registry, "target", path, settings=FAST, after_table=stop_early)

    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("owner-secret")
    app = create_app(registry=db.registry)

    mark_queries = 0
    real_restore_mark = archive_store.restore_mark

    async def counting_restore_mark(conn: object) -> dict[str, object] | None:
        nonlocal mark_queries
        mark_queries += 1
        return await real_restore_mark(conn)  # type: ignore[arg-type]

    monkeypatch.setattr(archive_store, "restore_mark", counting_restore_mark)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client:
            # 1. No credentials -> 401, no leak of restore_incomplete, 0 DB mark queries
            for _ in range(10):
                for url in (
                    "/api/v1/notebooks/target",
                    "/api/v1/notebooks/target/sources",
                    "/dav/target/",
                ):
                    r = await client.get(url)
                    assert r.status_code == 401, (url, r.status_code, r.text)
                    assert "restore_incomplete" not in r.text
                    assert "測試 notebook" not in r.text
            assert mark_queries == 0

            # 2. Made-up token -> uniform 401 (not restore_incomplete), 0 DB mark queries
            for url in ("/api/v1/notebooks/target", "/api/v1/notebooks/target/sources"):
                r = await client.get(url, headers={"Authorization": "Bearer made-up-token"})
                assert r.status_code == 401, (url, r.status_code, r.text)
                assert r.json()["code"] != "restore_incomplete"
                assert "測試 notebook" not in r.text
            dav_bogus = await client.get(
                "/dav/target/", headers={"Authorization": "Basic dXNlcjpib2d1cw=="}
            )
            assert dav_bogus.status_code == 401
            assert "restore_incomplete" not in dav_bogus.text
            assert "測試 notebook" not in dav_bogus.text
            assert mark_queries == 0

            # 3. Owner token -> 409 restore_incomplete with detail
            owner_hdr = {"Authorization": "Bearer owner-secret"}
            owner_res = await client.get("/api/v1/notebooks/target/sources", headers=owner_hdr)
            assert owner_res.status_code == 409
            assert owner_res.json()["code"] == "restore_incomplete"
            assert "測試 notebook" in owner_res.json()["detail"]
            assert mark_queries == 1

            # 4. Healthy notebook costs 0 mark queries for the owner
            mark_queries = 0
            for _ in range(5):
                ok_res = await client.get(f"/api/v1/notebooks/{db.slug}/sources", headers=owner_hdr)
                assert ok_res.status_code == 200
            assert mark_queries == 0

            # 5. Unready notebook with no mark caches the "no mark" result across owner requests
            async with target.connection() as conn, transaction(conn):
                await archive_store.clear_mark(conn)
            db.registry.invalidate("target")
            mark_queries = 0
            for _ in range(5):
                unready_res = await client.get(
                    "/api/v1/notebooks/target/sources", headers=owner_hdr
                )
                assert unready_res.status_code == 409
                assert unready_res.json()["code"] == "database_needs_migration"
            assert mark_queries == 1
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_stop_before_drop_and_restore_clear_and_migrate_guard(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from glm.archive.errors import NotEmpty
    from glm.cli.main import app as cli_app
    from glm.store import archive as archive_store

    await seed_passages(db, 1, 5)
    path = tmp_path / "src.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)

    # Seed target with content that must not be dropped without --replace
    async with target.connection() as conn, transaction(conn):
        await sources.create(conn, SourceCreate(kind="note", title="不可刪除 Intact Note"))

    # Stop right after set_mark before drop_schema
    def stop_on_preparing(event: dict) -> None:
        if event.get("phase") == "preparing":
            raise RuntimeError("stopped before drop_schema")

    with pytest.raises(RestoreFailed, match="stopped"):
        await restore_file(
            db.registry,
            "target",
            path,
            replace=True,
            confirm="target",
            settings=FAST,
            progress=stop_on_preparing,
        )

    # 1. Even before drop_schema ran, set_mark put the notebook out of service in the same tx
    assert (await db.registry.probe("target", force=True)).state != "ready"

    # 2. A subsequent restore WITHOUT --replace must NOT waive the emptiness check!
    with pytest.raises(NotEmpty):
        await restore_file(db.registry, "target", path, settings=FAST)

    # 3. glm archive restore-clear target inspects the intact schema and clears the mark
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    runner = CliRunner()
    res_clear = await asyncio.to_thread(
        runner.invoke, cli_app, ["archive", "restore-clear", "target", "--json"]
    )
    assert res_clear.exit_code == 0, res_clear.output
    clear_data = json.loads(res_clear.stdout)
    assert clear_data["cleared"] is True
    assert (await db.registry.probe("target", force=True)).state == "ready"
    async with target.connection() as conn:
        kept = await one(conn, "select title from sources")
        assert kept == {"title": "不可刪除 Intact Note"}

    # 4. If a mark in state='migrating' remains after migrations are intact, probe still != ready
    async with target.connection() as conn:
        await archive_store.set_mark(
            conn,
            restore_id="01JMIGRATING00000000000000",
            state="migrating",
            phase="migrating",
            actor="user:cli",
            archive={"file": "src.glma"},
            target={"dropped": True},
        )
    assert (await db.registry.probe("target", force=True)).state != "ready"
    async with target.connection() as conn, transaction(conn):
        await archive_store.execute(
            conn,
            "update archive_restore set updated_at = systimestamp - interval '120' second",
        )
    from glm.archive.restore import clear_restore_mark

    assert (await clear_restore_mark(db.registry, "target", settings=FAST))["cleared"]

    # 5. Half-dropped schema refuses restore-clear
    def stop_after_one(table: str, done: int) -> None:
        if done == 1:
            raise RuntimeError("stopped mid-load")

    with pytest.raises(RestoreFailed):
        await restore_file(
            db.registry,
            "target",
            path,
            replace=True,
            confirm="target",
            settings=FAST,
            after_table=stop_after_one,
        )
    res_refused = await asyncio.to_thread(
        runner.invoke, cli_app, ["archive", "restore-clear", "target"]
    )
    assert res_refused.exit_code == 4


async def test_concurrent_restores_one_wins_one_refused(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path
) -> None:
    from glm.archive.errors import RestoreRunning
    from glm.archive.runs import status_from_mark

    await seed_passages(db, 2, 15)
    path = tmp_path / "concurrent.glma"
    await export_file(db.registry, db.slug, path, without_credentials=True, settings=FAST)

    live = ArchiveSettings(**{**FAST.model_dump(), "running_seconds": 60})
    # status_from_mark treats state='migrating' with fresh age_seconds as running
    st = status_from_mark(
        {"restore_id": "R1", "state": "migrating", "phase": "migrating", "age_seconds": 2},
        live,
    )
    assert st["state"] == "running"

    outcomes = await asyncio.gather(
        restore_file(db.registry, "target", path, settings=live),
        restore_file(db.registry, "target", path, settings=live),
        return_exceptions=True,
    )
    successes = [o for o in outcomes if isinstance(o, dict) and o.get("verification", {}).get("ok")]
    refusals = [o for o in outcomes if isinstance(o, RestoreRunning)]
    assert len(successes) == 1, outcomes
    assert len(refusals) == 1, outcomes


async def test_worker_and_scheduler_skip_notebook_during_restore(  # noqa: F811
    db: Sandbox,
) -> None:
    from glm.dto import ScheduleSpec
    from glm.jobs.worker import Worker
    from glm.store import archive as archive_store
    from glm.store import jobs, schedules

    async with db.connection() as conn, transaction(conn):
        job = await jobs.enqueue(conn, "notebook.reembed", {"embedding": "fake"})
        sched = await schedules.upsert(
            conn,
            "during-restore",
            "notebook.reembed",
            ScheduleSpec(interval_seconds=60),
            {"embedding": "fake"},
        )
        await archive_store.execute(
            conn,
            "update schedules set next_run_at = systimestamp - interval '10' minute where id = :id",
            {"id": sched.id},
        )
    async with db.connection() as conn:
        await archive_store.set_mark(
            conn,
            restore_id="01JWORKER00000000000000000",
            state="restoring",
            phase="loading",
            actor="user:cli",
            archive={"file": "x.glma"},
            target={"dropped": False},
        )
    db.registry.invalidate(db.slug)

    worker = Worker(db.registry)
    claimed = await worker.tick()
    await worker.drain()
    assert claimed == 0

    async with db.connection() as conn:
        after_job = await jobs.get(conn, job.id)
        assert after_job is not None and after_job.state == "queued" and after_job.attempts == 0
        all_scheds = await schedules.list_schedules(conn)
        after_sched = next((s for s in all_scheds if s.id == sched.id), None)
        assert after_sched is not None and after_sched.last_run_at is None


async def test_cut_download_writes_interrupted_audit_record(  # noqa: F811
    db: Sandbox,
) -> None:
    from glm.archive.export import export_stream

    await seed_passages(db, 3, 25)
    slow = ArchiveSettings(**{**FAST.model_dump(), "fetch_rows": 10})
    stream = export_stream(db.registry, db.slug, without_credentials=True, settings=slow)
    first_chunk = await anext(stream)
    assert len(first_chunk) > 0
    await stream.aclose()

    async with db.connection() as conn:
        entry = await one(
            conn,
            "select action, detail from audit_log where action='archive.export_failed' "
            "order by id desc fetch first 1 rows only",
        )
        assert entry is not None
        assert entry["detail"]["outcome"] == "interrupted"
        assert entry["detail"]["bytes"] >= len(first_chunk)
