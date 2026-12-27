"""All current features, through both public transports, with independent column hashes."""
# ruff: noqa: F811

import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from archive_support import (
    FAST,
    fake_profiles,
    fill_lived_in,
    table_snapshot,
    target,  # noqa: F401
    without_import_origins,
)  # noqa: F401
from conftest import Sandbox
from typer.testing import CliRunner

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.archive import catalog, fence
from glm.archive.restore import verify_file
from glm.cli.main import app as cli
from glm.db.sql import one, rows, transaction
from glm.store import archive as store
from glm.store import chat, vectors


@pytest.mark.parametrize("transport", ["cli", "http"])
@pytest.mark.parametrize("secret", [None, "臺灣研究封存密碼😀𠮷"])
async def test_all_features_round_trip(
    db: Sandbox,
    target: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    secret: str | None,
) -> None:
    facts = await fill_lived_in(db, tmp_path)
    # The fixture has stopped its workers. Capture independent hashes now: Oracle may
    # no longer reconstruct an old table definition when queried after the export.
    async with db.connection() as source:
        tables = await store.dictionary(source)
        sets = await vectors.list_sets(source)
        plan = catalog.plan(
            tables,
            vector_tables={s.table_name for s in sets},
            without_credentials=not bool(secret),
        )
        baseline = {table.name: await table_snapshot(source, table.name) for table in plan}
        original_jobs = {row["id"]: row for row in await rows(source, "select * from jobs")}
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    for name, value in FAST.model_dump().items():
        if value is not None:
            monkeypatch.setenv("GLM_ARCHIVE_" + name.upper(), str(value))
    path = tmp_path / "complete.glma"
    passfile = tmp_path / "secret"
    if secret is not None:
        passfile.write_text(secret)
        passfile.chmod(0o600)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://not-local",
        headers={"Authorization": "Bearer test-owner"},
    ) as http:
        try:
            if transport == "cli":
                runner = CliRunner()
                flags = (
                    ["--encrypt", "--passphrase-file", str(passfile)]
                    if secret
                    else ["--without-credentials"]
                )
                exported = await asyncio.to_thread(
                    runner.invoke,
                    cli,
                    [
                        "archive",
                        "export",
                        db.slug,
                        "-o",
                        str(path),
                        "--json",
                        *flags,
                    ],
                )
                assert exported.exit_code == 0, exported.output
                verified = await asyncio.to_thread(
                    runner.invoke,
                    cli,
                    [
                        "archive",
                        "verify",
                        str(path),
                        "--json",
                        *(["--passphrase-file", str(passfile)] if secret else []),
                    ],
                )
                assert verified.exit_code == 0, verified.output
                restored = await asyncio.to_thread(
                    runner.invoke,
                    cli,
                    [
                        "archive",
                        "import",
                        str(path),
                        "--into",
                        target.slug,
                        "--json",
                        *(
                            ["--passphrase-file", str(passfile), "--with-credentials"]
                            if secret
                            else []
                        ),
                    ],
                )
                assert restored.exit_code == 0, restored.output
                result = json.loads(restored.stdout)
            else:
                headers = {"X-Archive-Passphrase": quote(secret, safe="")} if secret else {}
                response = await http.get(f"/api/v1/notebooks/{db.slug}/archive", headers=headers)
                assert response.status_code == 200, response.text
                path.write_bytes(response.content)
                response = await http.post(
                    f"/api/v1/notebooks/{target.slug}/archive/restore",
                    params={"with_credentials": bool(secret)},
                    headers=headers,
                    content=path.read_bytes(),
                )
                assert response.status_code == 202, response.text
                run = app.state.archive_restores.get(target.slug)
                await asyncio.wait_for(run.task, 120)
                assert run.state == "succeeded", run.status()
                result = run.result
            manifest = verify_file(path, secret)
            assert result["verification"]["ok"]
            assert manifest["contents"]["NOTE_ATTACHMENTS"]["rows"] > 0
            assert manifest["contents"]["PAGE_FEEDBACK"]["rows"] > 0
            # These are new user operations after the restore, not the fixture
            # operation admitted while the original target was bootstrapped.
            # A CLI restore used its own registry; refresh before admitting new work.
            assert (await db.registry.probe(target.slug, force=True)).state == "ready"
            with fence.operation():
                async with target.connection() as dest:
                    for table in plan:
                        expected = list(baseline[table.name])
                        actual = await table_snapshot(dest, table.name)
                        columns = [c.name for c in table.columns]
                        if table.omitted:
                            expected = []
                        else:
                            cleared = {
                                i
                                for i, c in enumerate(table.columns)
                                if c.clear or (c.credential and not secret)
                            }
                            expected = [
                                tuple(None if i in cleared else v for i, v in enumerate(row))
                                for row in expected
                            ]
                        if table.name == "NOTEBOOK":
                            actual = without_import_origins(actual, columns.index("SETTINGS"))
                        if table.name == "AUDIT_LOG":
                            index = columns.index("ACTION")
                            actual = [r for r in actual if r[index] != "notebook.restored"]
                        elif table.name == "JOBS":
                            # A credential-free copy leaves out channel jobs. Every other
                            # snapshot job is preserved. Only the running job is normalized.
                            if not secret:
                                kind_index = columns.index("KIND")
                                expected = [
                                    row
                                    for row in expected
                                    if not str(row[kind_index]).startswith("channel.")
                                ]
                                original_jobs = {
                                    ident: row
                                    for ident, row in original_jobs.items()
                                    if not str(row["kind"]).startswith("channel.")
                                }
                            before = original_jobs
                            after = {r["id"]: r for r in await rows(dest, "select * from jobs")}
                            assert before.keys() == after.keys()
                            for ident, value in before.items():
                                if ident == facts["running_job"]:
                                    assert after[ident]["state"] == "queued"
                                    assert after[ident]["attempts"] == value["attempts"] - 1
                                    assert (
                                        after[ident]["locked_by"]
                                        is after[ident]["lease_until"]
                                        is None
                                    )
                                    assert after[ident]["progress"] == {}
                            # Hash every other column, preserving associations through ID.
                            normalized = {
                                "STATE",
                                "ATTEMPTS",
                                "LOCKED_BY",
                                "LEASE_UNTIL",
                                "PROGRESS",
                                "RUN_AFTER",
                                "STARTED_AT",
                                "LAST_ERROR",
                            }
                            for column in normalized:
                                i = columns.index(column)
                                id_index = columns.index("ID")
                                expected = [
                                    tuple(actual_value if j == i else v for j, v in enumerate(row))
                                    if row[id_index] == facts["running_job"]
                                    else row
                                    for row in expected
                                    for actual_value in [
                                        next(r[i] for r in actual if r[id_index] == row[id_index])
                                    ]
                                ]
                        expected.sort(key=repr)
                        actual.sort(key=repr)
                        assert actual == expected, table.name
                        hashes = {
                            name: hashlib.sha256(
                                repr(sorted((r[i] for r in actual), key=repr)).encode()
                            ).hexdigest()
                            for i, name in enumerate(columns)
                        }
                        print(
                            "COLUMN_HASHES",
                            transport,
                            bool(secret),
                            table.name,
                            len(actual),
                            json.dumps(hashes),
                            flush=True,
                        )
                    attachment = await one(
                        dest,
                        "select byte_size from note_attachments where id=:id",
                        {"id": facts["attachment"]["id"]},
                    )
                    assert attachment is not None
                    async with transaction(dest):
                        thread = await chat.create_thread(dest)
                answers = Answers(db.registry, fake_profiles(tmp_path))
                answer = await answers.answer(
                    await answers.prepare(
                        target.slug, thread.id, MessageRequest(content="Solar panels")
                    )
                )
                assert answer.assistant_message.citations
                citation = answer.assistant_message.citations[0]
                passage = await http.get(
                    f"/api/v1/notebooks/{target.slug}/sources/{citation.source_id}/content",
                    params={
                        "version": citation.version,
                        "start": citation.char_start,
                        "end": citation.char_end,
                    },
                )
                assert passage.status_code == 200, passage.text
                assert passage.json()["text"] == citation.quote
                page = await http.get(
                    f"/api/v1/notebooks/{target.slug}/messages/{facts['page_id']}/page"
                )
                assert page.status_code == 200 and "<!doctype html>" in page.text.lower()
                attached = await http.get(
                    f"/api/v1/notebooks/{target.slug}/notes/attachments/{facts['attachment']['id']}"
                )
                assert attached.content == "附加檔案 😀𠮷".encode()
        finally:
            await app.state.token_usage.close()
