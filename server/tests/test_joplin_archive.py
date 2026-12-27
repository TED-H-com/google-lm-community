# ruff: noqa: F811 -- pytest fixtures imported from the protocol module
import io
import tarfile
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from conftest import Sandbox, present
from test_joplin import STAMP, client, drain, note, put  # noqa: F401

from glm.db.sql import execute, rows, transaction
from glm.dto import now
from glm.jobs import scheduler
from glm.joplin.archive import export_archive, import_archive, stage
from glm.joplin.format import parse, serialize
from glm.store import joplin as store
from glm.store import schedules, sources


def archive(items: dict[str, bytes], link: bool = False) -> io.BytesIO:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, data in items.items():
            item = tarfile.TarInfo(name)
            item.size = len(data)
            if link:
                item.type, item.linkname, item.size = tarfile.SYMTYPE, "/etc/passwd", 0
            tar.addfile(item, io.BytesIO(data))
    output.seek(0)
    return output


async def test_reimport_keeps_overdue_scan_until_dispatch(db: Sandbox) -> None:
    await import_archive(db.registry, db.slug, archive({}))
    overdue = now() - timedelta(hours=1)
    async with db.connection() as conn, transaction(conn):
        await execute(
            conn,
            "update schedules set next_run_at=:at where name='joplin.scan'",
            {"at": overdue},
        )

    await import_archive(db.registry, db.slug, archive({}))
    async with db.connection() as conn, transaction(conn):
        schedule = next(s for s in await schedules.list_schedules(conn) if s.name == "joplin.scan")
        assert schedule.next_run_at == overdue
        assert await scheduler.tick(conn) == 1
        dispatched = next(
            s for s in await schedules.list_schedules(conn) if s.name == "joplin.scan"
        )
        assert dispatched.last_job_id is not None and dispatched.next_run_at > now()


async def test_import_filter_idempotence_export(db: Sandbox, tmp_path: Path) -> None:
    folder, child, ident, resource, other = (uuid4().hex for _ in range(5))
    files = {
        f"{folder}.md": serialize(folder, 2, "Name"),
        f"{child}.md": serialize(child, 2, "Sub", parent_id=folder),
        f"{ident}.md": note(ident, f"Unicode 😀𠮷 [evidence](:/{resource})", parent_id=child),
        f"{resource}.md": serialize(
            resource, 4, "evidence.txt", mime="text/plain", file_extension="txt"
        ),
        f"resources/{resource}.txt": "台灣 evidence".encode(),
        f"{other}.md": note(other, "filtered"),
    }
    dry = await import_archive(
        db.registry, db.slug, archive(files), folders=["Name/Sub"], dry_run=True
    )
    assert dry["imported"] == 2
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
        assert not await store.catalog(conn)
    result = await import_archive(db.registry, db.slug, archive(files), folders=["Name/Sub"])
    assert result["imported"] == 2 and result["skipped"]["folder_filter"] == 1
    async with db.connection() as conn:
        assert not await rows(conn, "select path from joplin_files")
        assert len((await sources.list_sources(conn)).items) == 2
        source_id = present(await store.link(conn, ident))["source_id"]
        assert present(await sources.get(conn, source_id)).metadata["folder_path"] == "Name/Sub"
    second = await import_archive(db.registry, db.slug, archive(files), folders=["Name/Sub"])
    assert second["imported"] == 0
    files[f"{ident}.md"] = note(ident, f"changed😀𠮷 [evidence](:/{resource})", parent_id=child)
    changed = await import_archive(db.registry, db.slug, archive(files), folders=["Name/Sub"])
    assert changed["imported"] == 1
    async with db.connection() as conn:
        assert present(await store.link(conn, ident))["source_id"] == source_id
    out = io.BytesIO()
    assert await export_archive(db.registry, db.slug, out) == 1
    out.seek(0)
    with stage(out) as exported:
        item = parse(exported[f"{ident}.md"].read_bytes())
        assert item.body.startswith("changed😀𠮷")
        assert exported[f"resources/{resource}.txt"].read_bytes() == "台灣 evidence".encode()
    # RAW directory uses the same parser and source identity.
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "resources").mkdir()
    for name, data in files.items():
        (raw_dir / name).write_bytes(data)
    again = await import_archive(db.registry, db.slug, raw_dir, folders=["Name/Sub"])
    assert again["imported"] == 0


async def test_cli_export_creates_owner_only_archive(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os
    import stat

    from typer.testing import CliRunner

    from glm.cli.main import app as cli

    ident = uuid4().hex
    await import_archive(
        db.registry, db.slug, archive({f"{ident}.md": note(ident, "private notebook text")})
    )
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    path = tmp_path / "private.jex"
    runner = CliRunner()
    old_umask = os.umask(0o022)
    try:
        result = await asyncio.to_thread(
            runner.invoke, cli, ["joplin", "export", db.slug, str(path)]
        )
    finally:
        os.umask(old_umask)
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with tarfile.open(path) as exported:
        assert any(
            b"private notebook text" in member.read()
            for info in exported.getmembers()
            if (member := exported.extractfile(info)) is not None
        )
    original = path.read_bytes()
    again = await asyncio.to_thread(runner.invoke, cli, ["joplin", "export", db.slug, str(path)])
    assert again.exit_code != 0
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "name,link",
    [
        ("../escape", False),
        ("/absolute", False),
        ("resources/../../escape", False),
        ("resource", True),
    ],
)
def test_hostile_archive(name: str, link: bool) -> None:
    with pytest.raises(ValueError):
        with stage(archive({name: b"secret"}, link)):
            pytest.fail("Untrusted path was accepted")


async def test_management_wipe_and_exclusions(client: httpx.AsyncClient, db: Sandbox) -> None:
    folder, ident = uuid4().hex, uuid4().hex
    await put(client, f"{folder}.md", serialize(folder, 2, "Private"))
    await put(client, f"{ident}.md", note(ident, parent_id=folder))
    await drain(db)
    # Switch from DAV Basic to the management Bearer credential.
    client.auth = httpx.Auth()
    client.headers["Authorization"] = "Bearer test-owner"
    root = "/api/v1/notebooks/test/joplin"
    result = await client.put(root + "/exclusions", json={"folders": ["Private"]})
    assert result.status_code == 200, result.text
    await drain(db)
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
    result = await client.get(root)
    assert result.json()["folders"][0]["excluded"]
    assert (
        await client.request("DELETE", root + "/items", json={"confirm": "wrong"})
    ).status_code == 422
    assert (
        await client.request("DELETE", root + "/items", json={"confirm": "test"})
    ).status_code == 200
    fresh = (await client.post(root + "/enable")).json()
    client.headers.pop("Authorization")
    client.auth = httpx.BasicAuth(fresh["username"], fresh["password"])
    assert (await client.get("/dav/test/info.json")).status_code == 503
    assert (
        await client.request("PROPFIND", "/dav/test/", headers={"Depth": "1"})
    ).status_code == 503
    assert "@" in fresh["url"]
    assert (await client.get(fresh["url"] + "info.json")).status_code == 200
    # Scope is independent of the informational username.
    async with db.connection() as conn, transaction(conn):
        from glm.dto import TokenCreate
        from glm.store import tokens

        reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
    assert (
        await client.get(fresh["url"] + "info.json", auth=("whatever", reader.token))
    ).status_code == 403


async def test_unknown_encrypted_locked_conflicts_info_merge(
    client: httpx.AsyncClient, db: Sandbox
) -> None:
    unknown, conflict, locked, normal = (uuid4().hex for _ in range(4))
    data = serialize(unknown, 987, "", future_field="untouched")
    await put(client, f"{unknown}.md", data)
    assert (await client.get(f"/dav/test/{unknown}.md")).content == data
    await put(client, f"{conflict}.md", note(conflict, is_conflict=1))
    await put(client, f"{locked}.md", note(locked, "JLD01cipher", is_locked=1))
    await put(client, f"{normal}.md", note(normal))
    await drain(db)
    async with db.connection() as conn:
        assert len((await sources.list_sources(conn)).items) == 1
        assert present(await store.catalog_item(conn, unknown))["skip_reason"] == "unsupported_type"
    # Clients merge info, gateway saves byte-for-byte, even encryption timestamps.
    info = (await client.get("/dav/test/info.json")).json()
    info.update(
        e2ee={"value": True, "updatedTime": 123}, masterKeys=[{"id": "key", "content": "cipher"}]
    )
    import json

    data = json.dumps(info, indent="\t").encode()
    await put(client, "info.json", data)
    await drain(db)
    assert (await client.get("/dav/test/info.json")).content == data
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
        assert await rows(conn, "select id from audit_log where action='joplin.info.write'")
    info["e2ee"] = {"value": False, "updatedTime": 124}
    await put(client, "info.json", json.dumps(info).encode())
    await drain(db)
    async with db.connection() as conn:
        assert len((await sources.list_sources(conn)).items) == 1


async def test_document_ocr_and_reimport_blob_change(db: Sandbox) -> None:
    from glm.joplin.projection import ocr_id
    from glm.store import blobs

    ident = uuid4().hex
    files = {
        f"{ident}.md": serialize(
            ident,
            4,
            "scanned.pdf",
            mime="application/pdf",
            file_extension="pdf",
            ocr_text="OCR 臺灣 😀𠮷",
        ),
        f"resources/{ident}.pdf": b"%PDF-scanned-original",
    }
    await import_archive(db.registry, db.slug, archive(files))
    async with db.connection() as conn:
        assert len((await sources.list_sources(conn)).items) == 2
        link = present(await store.link(conn, ocr_id(ident)))
        assert await blobs.get(conn, link["ingest_sha"]) == "OCR 臺灣 😀𠮷".encode()
        original = present(await store.link(conn, ident))
        assert await blobs.get(conn, original["ingest_sha"]) == b"%PDF-scanned-original"
    files[f"resources/{ident}.pdf"] = b"%PDF-new-blob-same-metadata"
    result = await import_archive(db.registry, db.slug, archive(files))
    assert result["imported"] == 1
    # An encrypted re-import withdraws both original and OCR plaintext projections.
    files[f"{ident}.md"] = serialize(
        ident, 4, "", encryption_applied=1, encryption_cipher_text="JED01encrypted"
    )
    files[f"resources/{ident}.pdf"] = b"JED01blob"
    await import_archive(db.registry, db.slug, archive(files))
    async with db.connection() as conn:
        assert not (await sources.list_sources(conn)).items
        assert await store.catalog_item(conn, ocr_id(ident)) is None
        assert not await blobs.exists(conn, link["ingest_sha"])


def test_oversized_pax_header_is_rejected_before_reading() -> None:
    header = tarfile.TarInfo("extended")
    header.type = tarfile.XHDTYPE
    header.size = 100000000
    with pytest.raises(ValueError, match="header is too large"):
        with stage(io.BytesIO(header.tobuf() + b"\0" * 1024)):
            pytest.fail("unbounded extended header accepted")


async def test_streamed_import_job_and_cli(
    db: Sandbox, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    import asyncio
    import json
    import os
    import shutil

    from glm.jobs.worker import Worker
    from glm.store import jobs

    ident = uuid4().hex
    data = archive(
        {
            f"{ident}.md": note(
                ident,
                "API archive 😀𠮷",
                user_data=json.dumps({"org.google-lm": {"provenance": {"v": "derived", "t": 1}}}),
            )
        }
    )
    client.auth = httpx.Auth()
    client.headers["Authorization"] = "Bearer test-owner"
    result = await client.post("/api/v1/notebooks/test/joplin/import", content=data.getvalue())
    assert result.status_code == 202, result.text
    job_id = result.json()["job_id"]
    worker = Worker(db.registry)
    task = asyncio.create_task(worker.run())
    try:
        completed = None
        for _ in range(100):
            async with db.connection() as conn:
                completed = await jobs.get(conn, job_id)
            if completed and completed.state in {"failed", "succeeded"}:
                break
            await asyncio.sleep(0.05)
        assert completed and completed.state == "succeeded", completed
        assert completed.result and completed.result["imported"] == 1
        async with db.connection() as conn:
            link = present(await store.link(conn, ident))
            assert present(await sources.get(conn, link["source_id"])).provenance == "derived"
            assert await store.get_bytes(conn, f"{ident}.md") is None
    finally:
        worker.stop()
        await asyncio.wait_for(task, 10)
    binary = shutil.which("uv")
    assert binary
    env = {**os.environ, "GLM_DATABASES_FILE": str(db.path)}
    for args in (
        ("status", "test"),
        ("disable", "test"),
        ("enable", "test"),
        ("reproject", "test"),
        ("export", "test", str(tmp_path / "cli.jex")),
        ("import", "test", str(tmp_path / "cli.jex"), "--dry-run"),
    ):
        proc = await asyncio.create_subprocess_exec(
            binary,
            "run",
            "--no-sync",
            "glm",
            "joplin",
            *args,
            cwd=Path(__file__).parent.parent,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        except BaseException:
            proc.kill()
            await proc.wait()
            raise
        assert proc.returncode == 0, stderr.decode()
        assert isinstance(json.loads(stdout), dict)


async def test_import_receipt_survives_worker_retry(db: Sandbox) -> None:
    from glm.jobs.context import JobContext
    from glm.jobs.handlers.joplin import import_jex
    from glm.store import blobs, jobs

    ident = uuid4().hex
    async with db.connection() as conn, transaction(conn):
        blob = await blobs.put(conn, archive({f"{ident}.md": note(ident)}).getvalue())
        await jobs.enqueue(conn, "joplin.import", {"raw_sha256": blob.sha256})
        first = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
    result = await import_jex(JobContext(db.registry, db.slug, first), first.payload)
    async with db.connection() as conn, transaction(conn):
        assert not await blobs.exists(conn, blob.sha256)
        await jobs.fail(conn, first, "completion interrupted", backoff_seconds=0)
        retry = present(await jobs.claim(conn, "test", 60, kinds={"joplin.import"}))
    assert await import_jex(JobContext(db.registry, db.slug, retry), retry.payload) == result
