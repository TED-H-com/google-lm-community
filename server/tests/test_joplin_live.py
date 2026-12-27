"""Released Joplin executable as a black-box test client; no Joplin code is imported."""

import asyncio
import os
import shutil
import socket
import tempfile
import time
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox
from joplin_support import NotebookAPI, eventually

from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.joplin.format import parse
from glm.store import sources

pytestmark = pytest.mark.live


async def command(binary: str, profile: Path, *args: str, input_: str | None = None) -> str:
    batch = None
    if input_ is not None:
        batch = tempfile.NamedTemporaryFile(mode="w+", dir=profile.parent, suffix=".txt")
        batch.write(input_)
        batch.flush()
        args = ("batch", batch.name)
    proc = await asyncio.create_subprocess_exec(
        binary,
        "--profile",
        str(profile),
        "--no-welcome",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), 120)
    except BaseException:
        proc.kill()
        await proc.wait()
        raise
    finally:
        if batch is not None:
            batch.close()
    text = output.decode()
    assert proc.returncode == 0, text
    assert "Error:" not in text and "Last error:" not in text, text
    return text


async def export(binary: str, profile: Path, path: Path) -> dict:
    await command(binary, profile, "export", str(path), "--format", "raw")
    files = await asyncio.to_thread(lambda: list(path.glob("*.md")))
    return {item.id: item for file in files if (item := parse(file.read_bytes())).type == 1}


@pytest.mark.parametrize("local", [True, False], ids=["loopback-enhanced", "hostname-basic"])
async def test_real_joplin_two_profiles(db: Sandbox, tmp_path: Path, local: bool) -> None:
    binary = os.environ.get("GLM_JOPLIN_BINARY")
    if not binary:
        pytest.skip("Use dev/joplin-live.sh or set GLM_JOPLIN_BINARY to the installed npm client")
    host = "127.0.0.1" if local else socket.gethostname()
    address = socket.gethostbyname(host)
    with socket.socket() as reservation:
        reservation.bind((address, 0))
        port = reservation.getsockname()[1]
    models = tmp_path / "models.toml"
    models.write_text('[defaults]\nchat="test"\nfast="test"\n[profiles.test]\nprovider="fake"\n')
    env = {
        **os.environ,
        "GLM_DATABASES_FILE": str(db.path),
        "GLM_OWNER_TOKEN": "live-owner",
        "GLM_AUTH_DISABLED": "false",
        "GLM_MODELS_FILE": str(models),
    }
    # Measure with the production defaults: 1 s worker poll, 10 s idle backoff,
    # 30 s repair/publication scan. Ignore any developer-shell timing overrides.
    for key in ("GLM_WORKER_POLL_SECONDS", "GLM_WORKER_IDLE_SECONDS", "GLM_JOPLIN_SCAN_SECONDS"):
        env.pop(key, None)
    glm = shutil.which("glm")
    assert glm
    log_file = (tmp_path / "process.log").open("w+")
    processes = []
    http = httpx.AsyncClient(base_url=f"http://{host}:{port}", trust_env=False, timeout=30)
    api = NotebookAPI(http, "live-owner")
    try:
        for args in (("serve", "--host", address, "--port", str(port)), ("worker",)):
            processes.append(
                await asyncio.create_subprocess_exec(
                    glm, *args, env=env, stdout=log_file, stderr=log_file
                )
            )
        for _ in range(100):
            try:
                if (await http.get("/api/v1/health")).status_code == 200:
                    break
            except httpx.ConnectError:
                pass
            await asyncio.sleep(0.1)
        else:
            pytest.fail("API failed to start")
        settings = await api.json("POST", "/joplin/enable")
        a, b = tmp_path / "A", tmp_path / "B"
        for profile in (a, b):
            await command(
                binary,
                profile,
                "batch",
                "-",
                input_=(
                    "config sync.target 6\n"
                    f"config sync.6.path {settings['url']}\n"
                    f"config sync.6.username {settings['username']}\n"
                    f"config sync.6.password {settings['password']}\n"
                ),
            )
        attachment = tmp_path / "evidence.txt"
        attachment.write_text("Attachmentquartz evidence 附件證據 😀𠮷")
        # Exactly 2,000 Unicode code points, including astral characters before the
        # searchable sentence. The attachment belongs to the other note.
        lead = "😀𠮷 台灣資料記錄了天文觀測。 Observatory evidence is recorded here. "
        body = (lead + "Research records are kept in the notebook. " * 60)[:2000]
        assert len(body) == 2000
        print(f"LIVE {host}: released client configured with two isolated profiles")
        await command(
            binary,
            a,
            "batch",
            "-",
            input_=(
                'mkbook Research\nuse Research\nmknote "研究 English"\n'
                f'set "研究 English" body "{body}"\n'
                'mknote "Delete me"\nset "Delete me" body "Withdrawable evidence"\n'
                f'attach "Delete me" "{attachment}"\n'
            ),
        )
        sync_output = await command(binary, a, "sync")
        finished_sync = time.perf_counter()
        print(sync_output.strip())
        hits = await api.found("Observatory")
        elapsed = time.perf_counter() - finished_sync
        note_id = hits[0]["source"]["id"]
        print(
            f"LIVE TIMING {host}: 2000-character note sync finished -> search found: "
            f"{elapsed:.3f}s (default worker poll=1s, idle<=10s, scan=30s; fake embedder)"
        )
        projected = await api.ready(3)
        assert sum(s["kind"] == "note" for s in projected) == 2
        assert sum(s["kind"] == "file" for s in projected) == 1
        attachment_source = next(s for s in projected if s["kind"] == "file")
        assert attachment_source["metadata"]["filename"] == "evidence.txt"
        assert (await api.search("台灣資料", note_id))[0]["source"]["id"] == note_id
        hit = (await api.search("Observatory", note_id))[0]
        assert "😀𠮷" in hit["chunk"]["text"]
        await api.assert_hit_content(hit)
        assert await api.search("Attachmentquartz", attachment_source["id"])
        await api.assert_managed(note_id)
        answer = await api.json(
            "POST",
            "/ask",
            json={"question": "What Observatory evidence is recorded?", "source_ids": [note_id]},
        )
        message = answer["message"]
        assert message["status"] == "completed", message
        assert message["model"]["provider"] == "fake"
        assert message["citations"], message
        for citation in message["citations"]:
            assert citation["source_id"] == note_id
            assert citation["quote"] and citation["quote"] in body
            assert citation["available"]
        await command(binary, b, "sync")
        first_a = await export(binary, a, tmp_path / "exportA1")
        first_b = await export(binary, b, tmp_path / "exportB1")
        assert {k: (v.title, v.body) for k, v in first_a.items()} == {
            k: (v.title, v.body) for k, v in first_b.items()
        }
        assert any(i.body == body for i in first_b.values())
        assert any(
            p.read_bytes() == attachment.read_bytes()
            for p in (tmp_path / "exportB1/resources").glob("*")
        )
        print(
            f"LIVE {host}: 3 ready sources; bilingual search, attachment and cited answer verified"
        )
        version = next(s["current_version"] for s in projected if s["id"] == note_id)
        await command(
            binary,
            b,
            "batch",
            "-",
            input_='use Research\nset "研究 English" body "Profile B revisedquartz 更新 😀𠮷"\n',
        )
        await command(binary, b, "sync")
        await api.found("revisedquartz", note_id)
        current = await api.json("GET", f"/sources/{note_id}")
        assert current["status"] == "ready" and current["current_version"] > version
        assert not await api.search("Observatory")
        await command(binary, a, "sync")
        second_a = await export(binary, a, tmp_path / "exportA2")
        assert any(i.body == "Profile B revisedquartz 更新 😀𠮷" for i in second_a.values())
        print(f"LIVE {host}: B edit is a new searchable version; old text is absent")
        deleted_id = next(s["id"] for s in projected if s["title"] == "Delete me")
        assert await api.search("Withdrawable", deleted_id)
        await command(binary, b, "batch", "-", input_='use Research\nrmnote --force "Delete me"\n')
        await command(binary, b, "sync")
        await command(binary, a, "sync")
        remaining = await api.ready(2)
        assert deleted_id not in {s["id"] for s in remaining}
        assert not await api.search("Withdrawable")
        print(f"LIVE {host}: deleted note is absent from source list and search")
        created = await api.json(
            "POST",
            "/sources",
            json={"kind": "note", "title": "Notebook note", "text": "伺服器筆記 Server note 😀𠮷"},
        )
        server_id = created["source"]["id"]
        await api.ready(3)
        server_source = await api.json("GET", f"/sources/{server_id}")
        assert server_source["metadata"].get("managed_by") is None
        await eventually(
            lambda: api.json("GET", "/joplin"),
            lambda status: status["writeback"]["pending"] == 0,
            "next scan to publish the API-authored note",
        )
        for name, profile in (("A", a), ("B", b)):
            await command(binary, profile, "sync")
            notes = await export(binary, profile, tmp_path / ("published" + name))
            assert any(
                i.title == "Notebook note" and "伺服器筆記" in i.body for i in notes.values()
            )
        print(f"LIVE {host}: API-authored note arrived in both profiles")
        await command(
            binary,
            b,
            "batch",
            "-",
            input_='use google-lm\nset "Notebook note" body "Clientownedquartz 接手編輯 😀𠮷"\n',
        )
        await command(binary, b, "sync")
        await api.found("Clientownedquartz", server_id)
        updated = await api.json("GET", f"/sources/{server_id}")
        assert updated["status"] == "ready"
        assert updated["current_version"] > server_source["current_version"]
        assert updated["metadata"]["managed_by"] == "joplin"
        assert len(await api.sources()) == 3  # Client edits reuse the API-created source.
        await api.assert_managed(server_id)
        await command(binary, a, "sync")
        notes = await export(binary, a, tmp_path / "client-owned")
        assert any("Clientownedquartz" in i.body for i in notes.values())
        print(
            f"LIVE {host}: client edit reused API source and transferred ownership; API returns 409"
        )
    finally:
        await http.aclose()
        for process in processes:
            if process.returncode is None:
                process.terminate()
        for process in processes:
            try:
                await asyncio.wait_for(process.wait(), 30)
            except TimeoutError:
                process.kill()
                await process.wait()
        log_file.seek(0)
        log = log_file.read()
        log_file.close()
        if "Traceback" in log:
            print(log)


async def test_real_joplin_imports_gateway_jex(db: Sandbox, tmp_path: Path) -> None:
    from uuid import uuid4

    from test_joplin import note
    from test_joplin_archive import archive

    from glm.joplin.archive import export_archive, import_archive
    from glm.joplin.format import serialize

    binary = os.environ.get("GLM_JOPLIN_BINARY")
    if not binary:
        pytest.skip("Use dev/joplin-live.sh")
    ident, resource = uuid4().hex, uuid4().hex
    document = "Exported attachment 附件 😀𠮷".encode()
    await import_archive(
        db.registry,
        db.slug,
        archive(
            {
                f"{ident}.md": note(ident, f"原始筆記 😀𠮷 [file](:/{resource})"),
                f"{resource}.md": serialize(
                    resource, 4, "example.txt", mime="text/plain", file_extension="txt"
                ),
                f"resources/{resource}.txt": document,
            }
        ),
    )
    async with db.connection() as conn, transaction(conn):
        source = await sources.create(
            conn, SourceCreate(kind="note", title="Derived export", provenance="derived")
        )
        await sources.add_version(conn, source.id, "模型摘要 😀𠮷", [])
    output = tmp_path / "gateway.jex"
    with output.open("wb") as file:
        assert await export_archive(db.registry, db.slug, file) == 2
    profile = tmp_path / "import-profile"
    await command(binary, profile, "import", str(output), "--format", "jex")
    notes = await export(binary, profile, tmp_path / "roundtrip")
    assert len(notes) == 2
    assert any(n.title == "Derived export" and n.body == "模型摘要 😀𠮷" for n in notes.values())
    assert any("原始筆記 😀𠮷" in n.body for n in notes.values())
    files = await asyncio.to_thread(lambda: list((tmp_path / "roundtrip/resources").glob("*")))
    assert any(f.read_bytes() == document for f in files)
    print("LIVE JEX: released Joplin imported original/derived notes and attachment bytes")
