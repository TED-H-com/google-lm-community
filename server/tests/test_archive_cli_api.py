"""CLI commands, backup retention, HTTP download/restore SSE, and embedding-set mismatch."""
# ruff: noqa: F811

import asyncio
import json
from pathlib import Path

import pytest
from archive_support import (
    FAST,
    add_notebook,
    api_client,
    remove_notebook,
    run_worker,
    target,  # noqa: F401 - fixture
)
from conftest import Sandbox
from typer.testing import CliRunner

from glm.archive import backup as backups
from glm.archive.export import export_file
from glm.archive.fence import operation
from glm.archive.restore import restore_file, verify_file
from glm.cli.main import app as cli_app
from glm.db.lifecycle import initialize
from glm.db.sql import execute, one, transaction
from glm.dto import ChunkInput, SourceCreate, TokenCreate
from glm.embed import FakeEmbedder, OracleOnnxEmbedder
from glm.jobs.worker import Worker
from glm.retrieve import search
from glm.retrieve.types import SearchRequest
from glm.store import archive, ingestion, jobs, sources, tokens, vectors

runner = CliRunner()


async def seed_small(db: Sandbox) -> str:
    text = "命令列與 API 封存測試 😀𠮷. Portable notebook archive test passage."
    async with db.connection() as conn, transaction(conn):
        src = await sources.create(conn, SourceCreate(kind="note", title="CLI 測試筆記"))
        await sources.add_version(
            conn,
            src.id,
            text,
            [ChunkInput(text_content=text, char_start=0, char_end=len(text))],
            embeddings=await FakeEmbedder().embed_documents([text]),
        )
        tok = await tokens.create(conn, TokenCreate(name="cli-tok", scopes=["read"]))
    return tok.token


async def test_cli_export_requires_explicit_overwrite(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    path = tmp_path / "existing.glma"
    path.write_bytes(b"existing backup")
    args = ["archive", "export", db.slug, "-o", str(path), "--without-credentials"]

    refused = await asyncio.to_thread(runner.invoke, cli_app, args)
    assert refused.exit_code != 0
    assert path.read_bytes() == b"existing backup"
    assert not await asyncio.to_thread(lambda: list(tmp_path.glob(".existing.glma.*.partial")))

    replaced = await asyncio.to_thread(runner.invoke, cli_app, [*args, "--overwrite"])
    assert replaced.exit_code == 0, replaced.output
    assert verify_file(path)["notebook"]["slug"] == db.slug


async def test_export_refuses_name_taken_during_verification(db: Sandbox, tmp_path: Path) -> None:
    path = tmp_path / "race.glma"

    def take_name(event: dict) -> None:
        if event.get("phase") == "verifying":
            path.write_bytes(b"another process won")

    with pytest.raises(FileExistsError):
        await export_file(db.registry, db.slug, path, settings=FAST, progress=take_name)
    assert path.read_bytes() == b"another process won"
    assert not await asyncio.to_thread(lambda: list(tmp_path.glob(".race.glma.*.partial")))


async def test_copy_preserves_a_preexisting_spool_name(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setattr(backups.secrets, "token_hex", lambda size: "f" * (2 * size))
    path = tmp_path / f"copy-{db.slug}-{os.getpid()}-{'f' * 12}.glma"
    path.write_bytes(b"preexisting spool file")
    failure: Exception | None = None
    try:
        await backups.copy(db.registry, db.slug, db.slug, spool_dir=tmp_path, settings=FAST)
    except Exception as exc:
        failure = exc
    assert path.exists(), "copy deleted a file it did not create"
    assert path.read_bytes() == b"preexisting spool file"
    assert isinstance(failure, FileExistsError)


async def test_concurrent_backups_in_one_second_keep_both_snapshots(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = backups.stamp()
    monkeypatch.setattr(backups, "stamp", lambda now=None: fixed)
    first, second = await asyncio.gather(
        backups.backup(db.registry, [db.slug], tmp_path, settings=FAST),
        backups.backup(db.registry, [db.slug], tmp_path, settings=FAST),
    )
    results = [first[0], second[0]]
    assert all(result["ok"] for result in results), results
    paths = {Path(result["file"]) for result in results}
    base = tmp_path / f"{db.slug}-{fixed}.glma"
    numbered = tmp_path / f"{db.slug}-{fixed}-1.glma"
    assert paths == {base, numbered}
    assert backups.backups_of(tmp_path, db.slug) == [base, numbered]
    for path in paths:
        assert verify_file(path)["notebook"]["slug"] == db.slug


async def test_backup_retention_sorts_collision_counters_numerically(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = backups.stamp()
    monkeypatch.setattr(backups, "stamp", lambda now=None: fixed)
    base = tmp_path / f"{db.slug}-{fixed}.glma"
    old = [base, *(tmp_path / f"{db.slug}-{fixed}-{n}.glma" for n in range(1, 11))]
    for path in old:
        path.write_bytes(b"older backup")
    assert backups.backups_of(tmp_path, db.slug) == old
    stale = tmp_path / f".{db.slug}-{fixed}-7.glma.0.partial"
    stale.write_bytes(b"interrupted")
    assert stale in backups._stale_partials(tmp_path, db.slug)

    result = (await backups.backup(db.registry, [db.slug], tmp_path, keep=2, settings=FAST))[0]
    assert result["ok"], result
    newest = tmp_path / f"{db.slug}-{fixed}-11.glma"
    assert backups.backups_of(tmp_path, db.slug) == [old[-1], newest]
    assert Path(result["file"]) == newest
    assert set(result["removed"]) == {path.name for path in old[:-1]}
    assert old[-1].read_bytes() == b"older backup"
    assert not stale.exists()
    assert verify_file(newest)["notebook"]["slug"] == db.slug


async def test_concurrent_keep_one_keeps_the_newest_snapshot(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three keep=1 backups in one second: a later publish must not reclaim a freed name."""
    fixed = backups.stamp()
    monkeypatch.setattr(backups, "stamp", lambda now=None: fixed)
    peers_finished = asyncio.Event()

    async def run(wait_for_peers: bool):
        if wait_for_peers:
            await peers_finished.wait()
        return (await backups.backup(db.registry, [db.slug], tmp_path, keep=1, settings=FAST))[0]

    delayed = asyncio.create_task(run(True))
    await asyncio.sleep(0)
    early = []
    for _ in range(2):
        early.append(await run(False))
    peers_finished.set()
    third = await delayed
    results = [*early, third]
    assert all(item["ok"] for item in results), results
    kept = backups.backups_of(tmp_path, db.slug)
    newest = Path(third["file"])
    assert kept == [newest], [path.name for path in kept]


@pytest.mark.parametrize("raw_false", ["false", "0", "no", "off"])
async def test_http_download_refuses_unencrypted_credentials_for_all_false_forms(
    db: Sandbox, raw_false: str
) -> None:
    http, app = await api_client(db)
    try:
        resp = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive?without_credentials={raw_false}"
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "plain_credentials_refused"
    finally:
        await http.aclose()
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_cli_export_verify_show_import_copy_and_backup(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_token = await seed_small(db)
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_RUNNING_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_MEMORY_KIB", "8192")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_ITERATIONS", "1")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_LANES", "1")
    spool = tmp_path / "spool"
    monkeypatch.setenv("GLM_SPOOL_DIR", str(spool))

    pw_file = tmp_path / "passphrase.txt"
    pw_file.write_text("cli-secret-passphrase-123\n", encoding="utf-8")
    wrong_pw = tmp_path / "wrong.txt"
    wrong_pw.write_text("wrong-passphrase-999\n", encoding="utf-8")

    # 1. export --encrypt --json
    enc_path = tmp_path / "exported.glma"
    res = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "export",
            db.slug,
            "-o",
            str(enc_path),
            "--encrypt",
            "--passphrase-file",
            str(pw_file),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    exported = json.loads(res.stdout)
    assert exported["encrypted"] is True and exported["verified"] is True

    # 2. verify & show (exit 0 with right passphrase, exit 3 with wrong passphrase or damaged)
    ver_ok = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "verify", str(enc_path), "--passphrase-file", str(pw_file), "--json"],
    )
    assert ver_ok.exit_code == 0, ver_ok.output
    assert json.loads(ver_ok.stdout)["ok"] is True

    ver_bad_pw = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "verify", str(enc_path), "--passphrase-file", str(wrong_pw)],
    )
    assert ver_bad_pw.exit_code == 3

    shown = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "show", str(enc_path), "--passphrase-file", str(pw_file)],
    )
    assert shown.exit_code == 0
    assert "測試 notebook" in shown.stdout and "encrypted" in shown.stdout

    # 3. status on empty target -> exit 0
    st = await asyncio.to_thread(runner.invoke, cli_app, ["archive", "status", "target", "--json"])
    assert st.exit_code == 0, st.output
    assert json.loads(st.stdout)["empty"] is True

    # 4. import into empty target -> exit 0
    imp = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "import",
            str(enc_path),
            "--into",
            "target",
            "--passphrase-file",
            str(pw_file),
            "--json",
        ],
    )
    assert imp.exit_code == 0, imp.output
    assert json.loads(imp.stdout)["verification"]["ok"] is True

    # 5. import again without --replace -> exit 4 (NotEmpty)
    imp_refused = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "import",
            str(enc_path),
            "--into",
            "target",
            "--passphrase-file",
            str(pw_file),
        ],
    )
    assert imp_refused.exit_code == 4
    assert "already holds content" in imp_refused.output

    # 6. import --replace with wrong --yes-replace -> exit 4
    imp_bad_confirm = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "import",
            str(enc_path),
            "--into",
            "target",
            "--replace",
            "--yes-replace",
            "wrong-slug",
            "--passphrase-file",
            str(pw_file),
        ],
    )
    assert imp_bad_confirm.exit_code == 4

    # 7. import --replace with matching --yes-replace -> exit 0
    imp_replace = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "import",
            str(enc_path),
            "--into",
            "target",
            "--replace",
            "--yes-replace",
            "target",
            "--passphrase-file",
            str(pw_file),
            "--json",
        ],
    )
    assert imp_replace.exit_code == 0, imp_replace.output

    # 8. Copy refuses a restored notebook with audit history, even after its sources are removed.
    assert (await db.registry.probe(target.slug, force=True)).state == "ready"
    with operation():
        async with target.connection() as conn, transaction(conn):
            await execute(conn, "delete from sources")
            await execute(conn, "delete from access_tokens")
    refused = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "copy", db.slug, "target", "--without-credentials", "--json"],
    )
    assert refused.exit_code == 4
    assert "audit_log" in refused.output

    copy_target, copy_name = await add_notebook(db, "copy-target", monkeypatch)
    try:
        await initialize(db.registry, copy_target.slug, "Copy target", "fake")
        cp = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["archive", "copy", db.slug, copy_target.slug, "--without-credentials", "--json"],
        )
        assert cp.exit_code == 0, cp.output
        assert not list(spool.glob("*.glma")), "temporary copy archive must not remain on disk"
        async with copy_target.connection() as conn:
            assert await tokens.verify(conn, secret_token, record_use=False) is None
    finally:
        await remove_notebook(db, copy_target.slug, copy_name)

    # 9. backup with --keep and failure handling
    backup_dir = tmp_path / "backups"
    first_b = await backups.backup(db.registry, [db.slug], backup_dir, keep=1, settings=FAST)
    assert first_b[0]["ok"] is True
    await asyncio.sleep(1.1)
    second_b = await backups.backup(db.registry, [db.slug], backup_dir, keep=1, settings=FAST)
    assert second_b[0]["ok"] is True and len(second_b[0]["removed"]) == 1
    assert len(backups.backups_of(backup_dir, db.slug)) == 1

    # CLI backup with a valid notebook and a nonexistent notebook -> exits 1, no secrets leaked
    mixed = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "backup", db.slug, "no_such_nb", "--dir", str(backup_dir), "--keep", "2"],
    )
    assert mixed.exit_code == 1
    assert f"backup ok: {db.slug}:" in mixed.output
    assert "backup failed: no_such_nb:" in mixed.output
    assert "cli-secret-passphrase-123" not in mixed.output


async def test_http_archive_download_and_restore_sse(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_token = await seed_small(db)
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_RUNNING_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_MEMORY_KIB", "8192")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_ITERATIONS", "1")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_LANES", "1")
    monkeypatch.setenv("GLM_SPOOL_DIR", str(tmp_path / "spool"))

    http, app = await api_client(db)
    try:
        # Non-owner bearer token is rejected with 401
        unauth = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive",
            headers={"Authorization": f"Bearer {secret_token}"},
        )
        assert unauth.status_code == 401

        # Owner download with encryption and without_credentials=true
        dl = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true",
            headers={"X-Archive-Passphrase": "http-passphrase-secret"},
        )
        assert dl.status_code == 200
        assert "attachment; filename=" in dl.headers.get("content-disposition", "")
        archive_path = tmp_path / "downloaded.glma"
        archive_path.write_bytes(dl.content)
        manifest = verify_file(archive_path, "http-passphrase-secret")
        assert manifest["without_credentials"] is True and manifest["encrypted"] is True

        # Audit log recorded archive.exported
        async with db.connection() as conn:
            exp_audit = await one(
                conn,
                "select action, detail from audit_log where action='archive.exported' "
                "order by id desc fetch first 1 rows only",
            )
            assert exp_audit is not None
            assert exp_audit["detail"]["encrypted"] is True

        # Restore into non-empty notebook (db) is refused with 409 notebook_not_empty
        not_empty = await http.post(
            f"/api/v1/notebooks/{db.slug}/archive/restore",
            content=dl.content,
            headers={"X-Archive-Passphrase": "http-passphrase-secret"},
        )
        assert not_empty.status_code == 409
        assert not_empty.json()["code"] == "notebook_not_empty"

        # Restore with wrong passphrase is refused with 422 archive_wrong_passphrase
        wrong_pw = await http.post(
            "/api/v1/notebooks/target/archive/restore",
            content=dl.content,
            headers={"X-Archive-Passphrase": "wrong-passphrase-value"},
        )
        assert wrong_pw.status_code == 422
        assert wrong_pw.json()["code"] == "archive_wrong_passphrase"

        # Restore into empty target succeeds and SSE stream ends with event: done
        started = await http.post(
            "/api/v1/notebooks/target/archive/restore",
            content=dl.content,
            headers={"X-Archive-Passphrase": "http-passphrase-secret"},
        )
        assert started.status_code == 202, started.text

        events_resp = await http.get("/api/v1/notebooks/target/archive/restore/events")
        assert events_resp.status_code == 200
        body = events_resp.text
        assert "event: status" in body
        assert "event: done" in body

        state_resp = await http.get("/api/v1/notebooks/target/archive/restore")
        assert state_resp.status_code == 200
        state_json = state_resp.json()
        assert state_json["restore"]["state"] == "succeeded"
        assert state_json["restore"]["verification"]["ok"] is True
        assert state_json["notebook"]["empty"] is False
    finally:
        await http.aclose()
        await app.state.token_usage.close()  # type: ignore[attr-defined]


@pytest.mark.parametrize("provider", ["oracle_onnx", "fake"])
@pytest.mark.parametrize("running", [False, True], ids=["queued", "running"])
async def test_matching_vectors_supersede_archived_rebuild(
    db: Sandbox, target: Sandbox, tmp_path: Path, provider: str, running: bool
) -> None:
    await seed_small(db)
    async with db.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        archived = await jobs.enqueue(
            conn, "notebook.reembed", {"embedding": provider}, dedupe_key="notebook.reembed"
        )
        if running:
            claimed = await jobs.claim(conn, "pre-archive-worker", 600, kinds=["notebook.reembed"])
            assert claimed is not None and claimed.id == archived.id

    staging = None
    if running:
        embedder = (
            FakeEmbedder() if provider == "fake" else OracleOnnxEmbedder(db.registry, db.slug)
        )
        async with db.connection() as conn:
            staging = await vectors.create_set(
                conn,
                provider,
                embedder.model,
                embedder.dims,
                {"reembed_job": archived.id, "previous_set": active.id},
            )

    path = tmp_path / "matching.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    # The worker below polls both notebooks.
    async with db.connection() as conn, transaction(conn):
        await jobs.cancel(conn, archived.id)
    result = await restore_file(db.registry, target.slug, path, settings=FAST)
    assert result["verification"]["ok"] is True
    assert result["reembedding"] is None
    async with target.connection() as conn:
        restored = await jobs.get(conn, archived.id)
        assert restored is not None and restored.state == "cancelled"
        assert restored.last_error and "Superseded" in restored.last_error
        assert restored.payload == archived.payload
        if staging:
            assert not (await vectors.get_set(conn, staging.id)).is_active
            assert await archive.has_table(conn, staging.table_name)

    await run_worker(db.registry)
    async with target.connection() as conn:
        assert (await vectors.active(conn)).id == active.id
        assert [item.id for item in await vectors.list_sets(conn)] == [active.id]
        if staging:
            assert not await archive.has_table(conn, staging.table_name)


@pytest.mark.parametrize("filled", [0, 1, 2], ids=["empty", "partial", "complete"])
async def test_chained_restore_vector_coverage(
    db: Sandbox, target: Sandbox, tmp_path: Path, filled: int
) -> None:
    passages = ["A portable notebook.", "還原測試的第二段。"]
    embedder = FakeEmbedder()
    embeddings = await embedder.embed_documents(passages)
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(conn, SourceCreate(kind="note", title="Restore"))
        version = await sources.add_version(
            conn,
            source.id,
            "".join(passages),
            [
                ChunkInput(text_content=passages[0], char_start=0, char_end=len(passages[0])),
                ChunkInput(
                    text_content=passages[1],
                    char_start=len(passages[0]),
                    char_end=sum(map(len, passages)),
                ),
            ],
            embeddings=embeddings,
        )
        await execute(conn, "update embedding_sets set model='other-model-v9' where is_active=1")

    first = tmp_path / "first.glma"
    await export_file(db.registry, db.slug, first, settings=FAST)
    initial = await restore_file(db.registry, target.slug, first, settings=FAST)
    archived_id = initial["reembedding"]["job_id"]
    if filled == 2:
        await run_worker(db.registry)
    async with target.connection() as conn, transaction(conn):
        active = await vectors.active(conn)
        if filled == 1:
            claimed = await jobs.claim(conn, "pre-archive-worker", 600, kinds=["notebook.reembed"])
            assert claimed is not None and claimed.id == archived_id
            await vectors.write(conn, active.id, version.chunk_ids[:1], embeddings[:1])
        assert await ingestion.embedding_progress(conn, active.id) == (filled, 2)
        prior = await jobs.get(conn, archived_id)
        assert prior is not None and prior.state == ("queued", "running", "succeeded")[filled]

    # Restore this second snapshot back into the same configured model.
    second = tmp_path / "second.glma"
    exported = await export_file(db.registry, target.slug, second, settings=FAST)
    assert exported["verified"]
    result = await restore_file(
        db.registry, target.slug, second, settings=FAST, replace=True, confirm=target.slug
    )
    assert result["verification"]["ok"]
    async with target.connection() as conn:
        assert (await vectors.active(conn)).id == active.id
        assert await ingestion.embedding_progress(conn, active.id) == (filled, 2)
        history = await jobs.list_jobs(conn)
        assert history.next_cursor is None
        rebuilds = [job for job in history.items if job.kind == "notebook.reembed"]
        archived = next(job for job in rebuilds if job.id == archived_id)
        live = [job for job in rebuilds if job.state in {"queued", "running"}]

    await run_worker(db.registry)
    async with target.connection() as conn:
        current = await vectors.active(conn)
        progress = await ingestion.embedding_progress(conn, current.id)
        hits = await vectors.nearest(conn, await embedder.embed_query(passages[1]))
        assert (progress, len(hits)) == ((2, 2), 2), result["reembedding"]
        assert {hit.chunk.id for hit in hits} == set(version.chunk_ids)
        if filled == 2:
            assert result["reembedding"] is None and not live
            assert archived.state == "succeeded" and len(rebuilds) == 1
            assert current.id == active.id
        else:
            assert archived.state == "cancelled" and "Superseded" in (archived.last_error or "")
            assert len(live) == 1 and live[0].state == "queued"
            assert live[0].payload == {"embedding": "fake"}
            assert result["reembedding"] == {"job_id": live[0].id}
            done = await jobs.get(conn, live[0].id)
            assert done is not None and done.state == "succeeded"
            assert current.params["reembed_job"] == live[0].id


@pytest.mark.parametrize("archived_state", ["none", "queued", "running"])
async def test_embedding_mismatch_queues_reembed_job(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, archived_state: str
) -> None:
    await seed_small(db)
    # Change source notebook's active embedding_set model name so it differs from target's
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update embedding_sets set model='other-model-v9' where is_active=1")
        archived = other = None
        if archived_state != "none":
            archived = await jobs.enqueue(
                conn,
                "notebook.reembed",
                {"embedding": "oracle_onnx"},
                dedupe_key="notebook.reembed",
            )
            if archived_state == "running":
                claimed = await jobs.claim(
                    conn, "pre-archive-worker", 600, kinds=["notebook.reembed"]
                )
                assert claimed is not None and claimed.id == archived.id
            other = await jobs.enqueue(conn, "archive.test.queued", {"keep": True})
    path = tmp_path / "mismatch.glma"
    await export_file(db.registry, db.slug, path, settings=FAST)
    # The worker polls both notebooks; leave the historical request only in the archive.
    if archived is not None:
        async with db.connection() as conn, transaction(conn):
            await jobs.cancel(conn, archived.id)

    result = await restore_file(db.registry, "target", path, settings=FAST)
    assert result["verification"]["ok"] is True
    assert result["reembedding"] is not None
    assert result["reembedding"]["job_id"] is not None

    async with target.connection() as conn:
        queued = await jobs.get(conn, result["reembedding"]["job_id"])
        assert queued is not None and queued.state == "queued"
        assert queued.payload == {"embedding": "fake"}, "Restore reused the wrong provider"
        history = await jobs.list_jobs(conn)
        assert history.next_cursor is None
        rebuilds = [job for job in history.items if job.kind == "notebook.reembed"]
        assert [job.id for job in rebuilds if job.state == "queued"] == [queued.id]
        if archived is None:
            assert len(rebuilds) == 1
        else:
            assert len(rebuilds) == 2
            assert other is not None
            assert queued.id != archived.id
            prior = await jobs.get(conn, archived.id)
            assert prior is not None and prior.state == "cancelled"
            assert prior.last_error is not None and "Superseded" in prior.last_error
            assert prior.payload == archived.payload
            unaffected = await jobs.get(conn, other.id)
            assert unaffected is not None and unaffected.state == "queued"
            assert unaffected.payload == other.payload

    # Running the worker executes notebook.reembed and populates target's active vector table
    worker = Worker(db.registry)
    try:
        async with asyncio.timeout(120):
            while True:
                await worker.tick()
                active = [task for tasks in worker.tasks.values() for task in tasks]
                if active:
                    await asyncio.gather(*active)
                async with target.connection() as conn:
                    done = await jobs.get(conn, result["reembedding"]["job_id"])
                assert done is not None and done.state not in {"failed", "cancelled"}, done
                if done.state == "succeeded":
                    break
                await asyncio.sleep(0.1)
    finally:
        worker.stop()
        await worker.drain()
    assert (await db.registry.pool(target.slug)).busy == 0
    async with target.connection() as conn:
        active_set = await vectors.active(conn)
        assert active_set.provider == "fake" and active_set.model == FakeEmbedder.model
        assert active_set.params["reembed_job"] == queued.id
    # The next snapshot must begin only after re-embedding's DDL and cleanup finish.
    next_path = tmp_path / "after-reembedding.glma"
    await export_file(db.registry, target.slug, next_path, settings=FAST)
    assert verify_file(next_path)["contents"]["SOURCES"]["rows"] == 1

    hits = await search(
        db.registry, "target", SearchRequest(query="Portable notebook archive", mode="vector", k=5)
    )
    assert len(hits.hits) == 1


async def test_empty_passphrase_and_passphrase_on_plain_cli_and_api(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_small(db)
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_RUNNING_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_MEMORY_KIB", "8192")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_ITERATIONS", "1")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_LANES", "1")
    monkeypatch.setenv("GLM_SPOOL_DIR", str(tmp_path / "spool"))

    # 1. export_file with empty passphrase must raise PassphraseTooShort, never write a plain file
    out_api = tmp_path / "should-not-exist.glma"
    from glm.archive.errors import PassphraseTooShort

    with pytest.raises(PassphraseTooShort):
        await export_file(db.registry, db.slug, out_api, passphrase="", settings=FAST)
    assert not out_api.exists()

    # 2. CLI export --encrypt with empty file, blank first line, short env, or empty prompt fails
    empty_pw = tmp_path / "empty.pw"
    empty_pw.write_text("", encoding="utf-8")
    blank_first_pw = tmp_path / "blank-first.pw"
    blank_first_pw.write_text("\nsecond-line-passphrase-123\n", encoding="utf-8")
    out_cli = tmp_path / "cli-empty.glma"

    for pw_file in (empty_pw, blank_first_pw):
        res = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            [
                "archive",
                "export",
                db.slug,
                "-o",
                str(out_cli),
                "--encrypt",
                "--passphrase-file",
                str(pw_file),
            ],
        )
        assert res.exit_code == 2, res.output
        assert not out_cli.exists()

    for bad_env in ("", "short"):
        monkeypatch.setenv("GLM_ARCHIVE_PASSPHRASE", bad_env)
        res_env = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["archive", "export", db.slug, "-o", str(out_cli), "--encrypt"],
        )
        assert res_env.exit_code == 2, res_env.output
        assert not out_cli.exists()
    monkeypatch.delenv("GLM_ARCHIVE_PASSPHRASE", raising=False)

    import getpass as getpass_mod

    import glm.cli.commands.archive as cli_archive

    monkeypatch.setattr(cli_archive, "_has_tty", lambda: True)
    monkeypatch.setattr(getpass_mod, "getpass", lambda _prompt="": "")
    res_prompt = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "export", db.slug, "-o", str(out_cli), "--encrypt"],
    )
    assert res_prompt.exit_code == 2, res_prompt.output
    assert not out_cli.exists()
    monkeypatch.setattr(cli_archive, "_has_tty", lambda: False)

    # 3. A plain archive rejects a supplied passphrase in verify_file, CLI, and HTTP restore
    plain_path = tmp_path / "plain.glma"
    await export_file(db.registry, db.slug, plain_path, without_credentials=True, settings=FAST)
    valid_pw = tmp_path / "valid.pw"
    valid_pw.write_text("correct horse battery\n", encoding="utf-8")

    with pytest.raises(Exception) as exc:
        verify_file(plain_path, "correct horse battery")
    assert getattr(exc.value, "code", None) == "archive_not_encrypted"

    for cmd in (
        ["archive", "verify", str(plain_path), "--passphrase-file", str(valid_pw)],
        ["archive", "show", str(plain_path), "--passphrase-file", str(valid_pw)],
        [
            "archive",
            "import",
            str(plain_path),
            "--into",
            "target",
            "--passphrase-file",
            str(valid_pw),
        ],
    ):
        res_plain = await asyncio.to_thread(runner.invoke, cli_app, cmd)
        assert res_plain.exit_code == 3, (cmd, res_plain.output)
        assert "not encrypted" in res_plain.output.lower()

    http, app = await api_client(db)
    try:
        dl_empty = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true",
            headers={"X-Archive-Passphrase": ""},
        )
        assert dl_empty.status_code == 422
        assert dl_empty.json()["code"] == "passphrase_too_short"

        dl_short = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true",
            headers={"X-Archive-Passphrase": "short"},
        )
        assert dl_short.status_code == 422
        assert dl_short.json()["code"] == "passphrase_too_short"

        restore_plain_with_pw = await http.post(
            "/api/v1/notebooks/target/archive/restore",
            content=plain_path.read_bytes(),
            headers={"X-Archive-Passphrase": "correct horse battery"},
        )
        assert restore_plain_with_pw.status_code == 422
        assert restore_plain_with_pw.json()["code"] == "archive_not_encrypted"
    finally:
        await http.aclose()
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_browser_cookie_download_and_restore_csrf(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from urllib.parse import quote

    import httpx
    from pydantic import SecretStr

    from glm.api.app import create_app

    await seed_small(db)
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_RUNNING_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_MEMORY_KIB", "8192")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_ITERATIONS", "1")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_LANES", "1")
    monkeypatch.setenv("GLM_SPOOL_DIR", str(tmp_path / "spool"))

    # 1. With auth_disabled=True, POST /restore without Authorization or X-GLM-Request: 1 -> 403
    db.registry.settings.auth_disabled = True
    app_local = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_local), base_url="http://127.0.0.1:8000"
    ) as local_client:
        no_hdr = await local_client.post(
            "/api/v1/notebooks/target/archive/restore", content=b"GLMARC\x00\x01\x00"
        )
        assert no_hdr.status_code == 403
        assert no_hdr.json()["code"] == "csrf_rejected"
    await app_local.state.token_usage.close()  # type: ignore[attr-defined]

    # 2. With auth_disabled=False, sign in via POST /api/v1/session (cookie session)
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr("browser-owner-token")
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client:
            login = await client.post(
                "/api/v1/session",
                json={"token": "browser-owner-token"},
                headers={"X-GLM-Request": "1"},
            )
            assert login.status_code == 200

            # Without X-GLM-Request: 1, both GET /archive and POST /archive/restore -> 403
            dl_no_csrf = await client.get(
                f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true"
            )
            assert dl_no_csrf.status_code == 403
            assert dl_no_csrf.json()["code"] == "csrf_rejected"

            post_no_csrf = await client.post(
                "/api/v1/notebooks/target/archive/restore", content=b"GLMARC\x00\x01\x00"
            )
            assert post_no_csrf.status_code == 403
            assert post_no_csrf.json()["code"] == "csrf_rejected"

            # Short Chinese passphrase (4 chars = 12 UTF-8 bytes) rejected as < 8 characters
            cn_short = quote("密碼密碼")
            dl_short_cn = await client.get(
                f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true",
                headers={"X-GLM-Request": "1", "X-Archive-Passphrase": cn_short},
            )
            assert dl_short_cn.status_code == 422
            assert dl_short_cn.json()["code"] == "passphrase_too_short"

            # Download with cookie session + X-GLM-Request: 1 + Chinese passphrase succeeds
            cn_pw = "臺灣密碼測試1234"
            dl_ok = await client.get(
                f"/api/v1/notebooks/{db.slug}/archive?without_credentials=true",
                headers={"X-GLM-Request": "1", "X-Archive-Passphrase": quote(cn_pw)},
            )
            assert dl_ok.status_code == 200
            cn_archive = tmp_path / "cn-browser.glma"
            cn_archive.write_bytes(dl_ok.content)
            manifest = verify_file(cn_archive, cn_pw)
            assert manifest["encrypted"] is True

            # Restore via cookie session + X-GLM-Request: 1 + Chinese passphrase succeeds
            started = await client.post(
                "/api/v1/notebooks/target/archive/restore",
                content=dl_ok.content,
                headers={"X-GLM-Request": "1", "X-Archive-Passphrase": quote(cn_pw)},
            )
            assert started.status_code == 202, started.text
            events = await client.get(
                "/api/v1/notebooks/target/archive/restore/events",
                headers={"X-GLM-Request": "1"},
            )
            assert "event: done" in events.text
    finally:
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_credentials_opt_in_both_directions(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from glm.db import migrations

    mig_dir = tmp_path / "migrations"
    shutil.copytree(migrations.default_directory(), mig_dir)
    future = max(m.version for m in migrations.discover()) + 1
    (mig_dir / f"{future:03d}_cred_col.sql").write_text(
        "alter table sources add (feed_secret varchar2(200));\n\n"
        "-- statement\n\n"
        "comment on column sources.feed_secret is 'Secret feed token (glm:archive=credential)';\n"
    )
    monkeypatch.setattr(migrations, "default_directory", lambda: mig_dir)
    for box in (db, target):
        async with box.connection() as conn:
            await migrations.migrate(conn, directory=mig_dir)

    secret_token = await seed_small(db)
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update sources set feed_secret = :s",
            {"s": "top-secret-hook"},
        )

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_ARCHIVE_SETTLE_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_RUNNING_SECONDS", "0")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_MEMORY_KIB", "8192")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_ITERATIONS", "1")
    monkeypatch.setenv("GLM_ARCHIVE_KDF_LANES", "1")
    monkeypatch.setenv("GLM_SPOOL_DIR", str(tmp_path / "spool"))

    # 1. CLI export without --encrypt, --without-credentials, or --plain-credentials refuses
    refused_out = tmp_path / "refused.glma"
    exp_refused = await asyncio.to_thread(
        runner.invoke, cli_app, ["archive", "export", db.slug, "-o", str(refused_out)]
    )
    assert exp_refused.exit_code == 2, exp_refused.output
    for flag in ("--encrypt", "--without-credentials", "--plain-credentials"):
        assert flag in exp_refused.output
    assert not refused_out.exists()

    # 2. CLI export with --plain-credentials writes plain archive with credentials
    plain_cred_path = tmp_path / "plain-with-cred.glma"
    exp_plain_cred = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "export", db.slug, "-o", str(plain_cred_path), "--plain-credentials", "--json"],
    )
    assert exp_plain_cred.exit_code == 0, exp_plain_cred.output
    assert json.loads(exp_plain_cred.stdout)["without_credentials"] is False

    # 3. CLI backup with no passphrase leaves credentials out, says so in output and JSON
    bdir = tmp_path / "bdir"
    bk_plain = await asyncio.to_thread(
        runner.invoke, cli_app, ["archive", "backup", db.slug, "--dir", str(bdir)]
    )
    assert bk_plain.exit_code == 0, bk_plain.output
    assert "without credentials" in bk_plain.stdout.lower()

    bk_json_res = await asyncio.to_thread(
        runner.invoke, cli_app, ["archive", "backup", db.slug, "--dir", str(bdir), "--json"]
    )
    assert bk_json_res.exit_code == 0, bk_json_res.output
    bk_items = json.loads(bk_json_res.stdout)
    assert bk_items[0]["without_credentials"] is True
    assert bk_items[0]["encrypted"] is False

    # 4. Importing an archive with credentials WITHOUT --with-credentials skips ACCESS_TOKENS
    #    and nulls SOURCES.FEED_SECRET (decided by target's markers, not the archive's claims)
    imp_default = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        ["archive", "import", str(plain_cred_path), "--into", "target", "--json"],
    )
    assert imp_default.exit_code == 0, imp_default.output
    imp_data = json.loads(imp_default.stdout)
    assert imp_data["verification"]["ok"] is True
    assert imp_data["credentials"]["with_credentials"] is False
    assert imp_data["credentials"]["rows_loaded"] == 0
    assert imp_data["credentials"]["rows_left_out"] >= 1
    assert imp_data["credentials"]["values_loaded"] == 0
    assert imp_data["credentials"]["values_left_out"] == 1

    async with target.connection() as conn:
        assert await tokens.verify(conn, secret_token, record_use=False) is None
        src_row = await one(conn, "select feed_secret from sources")
        assert src_row is not None and src_row["feed_secret"] is None

    # 5. Importing WITH --with-credentials loads both ACCESS_TOKENS and SOURCES.FEED_SECRET
    imp_with = await asyncio.to_thread(
        runner.invoke,
        cli_app,
        [
            "archive",
            "import",
            str(plain_cred_path),
            "--into",
            "target",
            "--replace",
            "--yes-replace",
            "target",
            "--with-credentials",
            "--json",
        ],
    )
    assert imp_with.exit_code == 0, imp_with.output
    imp_with_data = json.loads(imp_with.stdout)
    assert imp_with_data["credentials"]["with_credentials"] is True
    assert imp_with_data["credentials"]["rows_loaded"] >= 1
    assert imp_with_data["credentials"]["rows_left_out"] == 0
    assert imp_with_data["credentials"]["values_loaded"] == 1
    assert imp_with_data["credentials"]["values_left_out"] == 0

    async with target.connection() as conn:
        assert await tokens.verify(conn, secret_token, record_use=False) is not None
        src_row2 = await one(conn, "select feed_secret from sources")
        assert src_row2 is not None and src_row2["feed_secret"] == "top-secret-hook"

    # 6. HTTP download without passphrase refuses without_credentials=false (422)
    http, app = await api_client(db)
    try:
        dl_refused = await http.get(
            f"/api/v1/notebooks/{db.slug}/archive?without_credentials=false"
        )
        assert dl_refused.status_code == 422
        assert dl_refused.json()["code"] == "plain_credentials_refused"
    finally:
        await http.aclose()
        await app.state.token_usage.close()  # type: ignore[attr-defined]


async def test_section5_smaller_things_server(  # noqa: F811
    db: Sandbox, target: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ast
    import os

    from glm.archive import errors as archive_errors
    from glm.archive.export import partial_path
    from glm.store import archive as archive_store
    from glm.store import vectors

    await seed_small(db)

    # 5a. No SQL outside glm/db and glm/store: glm/archive/*.py must not import one/rows/execute
    archive_pkg = Path(archive_errors.__file__).parent
    forbidden_sql_imports: list[str] = []
    for py_file in sorted(archive_pkg.glob("*.py")):
        tree = ast.parse(py_file.read_text("utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "glm.db.sql":
                for alias in node.names:
                    if alias.name in ("one", "rows", "execute"):
                        forbidden_sql_imports.append(f"{py_file.name}:{alias.name}")
    assert forbidden_sql_imports == [], (
        f"SQL helpers imported outside store: {forbidden_sql_imports}"
    )

    # 5b. ddl_lock_timeout is reset to 0 after drop_schema / restore
    async with target.connection() as conn:
        row = await one(conn, "select value from v$parameter where name='ddl_lock_timeout'")
        assert row is not None and int(row["value"]) == 0

    # 5c. partial_path never collides for two runs in the same directory/second,
    #     and backup never deletes another running process's partial file
    out_file = tmp_path / "same.glma"
    p1 = partial_path(out_file)
    p2 = partial_path(out_file)
    assert p1 != p2, "two partial_path calls for the same target must not collide"

    backup_dir = tmp_path / "bdir_partial"
    backup_dir.mkdir(parents=True, exist_ok=True)
    live_other_pid = os.getppid()
    other_partial = backup_dir / f".{db.slug}-20261110T000000Z.glma.{live_other_pid}.partial"
    other_partial.write_bytes(b"in-progress-backup-from-live-process")
    bk_res = await backups.backup(db.registry, [db.slug], backup_dir, settings=FAST)
    assert bk_res[0]["ok"] is True
    assert other_partial.exists(), "backup must not delete another live process's partial file"

    # 5d. Leftover spool files are swept at start and when a run ends
    spool_dir = tmp_path / "spool_sweep"
    spool_dir.mkdir(parents=True, exist_ok=True)
    leftover_restore = spool_dir / "restore-target-deadbeef.glma"
    leftover_copy = spool_dir / "copy-source-deadbeef.glma"
    leftover_restore.write_bytes(b"leftover-restore")
    leftover_copy.write_bytes(b"leftover-copy")
    monkeypatch.setenv("GLM_SPOOL_DIR", str(spool_dir))
    db.registry.settings.spool_dir = spool_dir

    await backups.copy(db.registry, db.slug, "target", spool_dir=spool_dir, settings=FAST)
    assert not leftover_copy.exists(), "copy must sweep leftover copy files in spool_dir"
    assert not leftover_restore.exists(), "spool sweep must remove leftover restore files"

    # 5e. Dictionary and snapshot are read at the same point in time:
    #     if a new embedding set is created right before store.snapshot returns,
    #     the exported archive contains the new embedding set's table as well as its metadata.
    real_snapshot = archive_store.snapshot
    created_during_snapshot = False

    async def snapshot_with_new_set(conn: object, *, deadline: float = 15.0) -> tuple[int, object]:
        nonlocal created_during_snapshot
        if not created_during_snapshot:
            created_during_snapshot = True
            await vectors.create_set(conn, "fake", "concurrent-model-v2", 384)  # type: ignore[arg-type]
        return await real_snapshot(conn, deadline=deadline)  # type: ignore[arg-type]

    monkeypatch.setattr(archive_store, "snapshot", snapshot_with_new_set)
    concurrent_archive = tmp_path / "concurrent_set.glma"
    await export_file(db.registry, db.slug, concurrent_archive, settings=FAST)
    monkeypatch.setattr(archive_store, "snapshot", real_snapshot)

    mf = verify_file(concurrent_archive)
    set_tables = {s["table_name"].upper() for s in mf["embedding_sets"]}
    manifest_tables = {t["name"].upper() for t in mf["tables"]}
    assert set_tables <= manifest_tables, (
        f"embedding_sets tables {set_tables} missing from archive tables {manifest_tables}"
    )

    # 5f. Every server archive error code is in the web error catalogue (en and zh-Hant)
    repo_root = archive_pkg.parents[3]
    errors_ts = (repo_root / "web/src/features/archive/errors.ts").read_text("utf-8")
    en_json = json.loads(
        (repo_root / "web/src/features/archive/locales/en.json").read_text("utf-8")
    )
    zh_json = json.loads(
        (repo_root / "web/src/features/archive/locales/zh-Hant.json").read_text("utf-8")
    )
    required_codes = {
        cls.code
        for cls in vars(archive_errors).values()
        if isinstance(cls, type) and issubclass(cls, archive_errors.ArchiveError)
    } | {"csrf_rejected", "plain_credentials_refused", "download_too_large"}
    missing_codes = [
        c
        for c in sorted(required_codes)
        if f'"{c}"' not in errors_ts
        or f"archive.error.{c}" not in en_json
        or f"archive.error.{c}" not in zh_json
    ]
    assert missing_codes == [], f"Missing error codes in web catalogue: {missing_codes}"
