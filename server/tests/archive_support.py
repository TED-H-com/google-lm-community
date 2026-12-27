"""A second disposable notebook database (restore target) and helpers for archive tests."""

import array
import json
import os
import secrets
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args
from ingest_support import TEXT, documents
from pydantic import SecretStr

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.app import create_app
from glm.archive import catalog
from glm.archive.settings import ArchiveSettings
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import Connection, execute, identifier, rows, transaction
from glm.dto import ScheduleSpec, SourceCreate, TokenCreate
from glm.ingest import service as ingest
from glm.jobs.worker import Worker
from glm.joplin import projection
from glm.joplin.format import serialize
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.ops.database import call_limit
from glm.ops.settings import OpsSettings
from glm.store import archive as store
from glm.store import chat, jobs, schedules, tokens
from glm.store import vectors as vector_store

# Quick settings for tests: no readiness settle wait, cheap key derivation.
FAST = ArchiveSettings(
    settle_seconds=0,
    running_seconds=0,
    kdf_memory_kib=8 * 1024,
    kdf_iterations=1,
    kdf_lanes=1,
)
NOTE = "研究筆記：資料庫保存科學證據 😀 與 𠮷。Typed notes mix English and 繁體中文."


async def add_notebook(
    db: Sandbox, slug: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[Sandbox, str]:
    name = "GLMT_" + secrets.token_hex(12).upper()
    password_env = "GLM_SCHEMA_PASSWORD_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(password_env, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=admin_args()["dsn"], user=name, password_env=password_env)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])
    with db.path.open("a") as file:
        file.write(
            f'\n[databases.{slug}]\ndsn = "{config.dsn}"\nuser = "{name}"\n'
            f'password_env = "{password_env}"\nquota_gb = 20\n'
        )
    os.utime(db.path)
    await db.registry.entries()
    return Sandbox(db.registry, config, db.path, slug), name


async def remove_notebook(db: Sandbox, slug: str, name: str) -> None:
    text = db.path.read_text()
    marker = f"\n[databases.{slug}]"
    if marker in text:
        start = text.index(marker)
        end = text.find("\n[databases.", start + 1)
        db.path.write_text(text[:start] + (text[end:] if end >= 0 else "\n"))
        os.utime(db.path)
    await db.registry.entries()
    # Public close waits for retired pools too. A remaining ORA-01940 is a leak,
    # not something a retry/sleep should conceal.
    await db.registry.close()
    async with oracledb.connect_async(**admin_args()) as conn:
        from archive_sessions import record

        sessions = await rows(
            conn,
            "select sid,serial#,status,event,wait_class,process,program,module,action,"
            "client_identifier from v$session where username=:u",
            {"u": name},
        )
        record("before_drop", username=name, sessions=sessions)
        try:
            await execute(conn, f"drop user {identifier(name)} cascade")
        except oracledb.Error as exc:
            sessions = await rows(
                conn,
                "select sid,serial#,status,event,wait_class,process,program,module,action,"
                "client_identifier "
                "from v$session where username=:u",
                {"u": name},
            )
            exc.add_note(f"Owned archive test schema {name}; remaining sessions: {sessions}")
            raise


@pytest.fixture
async def target(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sandbox]:
    """An initialized, empty notebook ``target`` (fake embeddings) next to ``db``."""
    sandbox, name = await add_notebook(db, "target", monkeypatch)
    try:
        await initialize(db.registry, "target", "還原目標 target", "fake")
        yield sandbox
    finally:
        await remove_notebook(db, "target", name)


def fake_profiles(tmp_path: Path) -> Profiles:
    path = tmp_path / "models.toml"
    path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    return Profiles(ModelSettings(models_file=path))


async def run_worker(registry: Any, slug: str = "test") -> None:
    del slug
    worker = Worker(registry)
    for _ in range(3):
        await worker.tick()
        await worker.drain()


def joplin_note(ident: str, title: str, body: str) -> bytes:
    stamp = "2026-01-01T00:00:00.000Z"
    return serialize(ident, 1, title, body, created_time=stamp, updated_time=stamp)


async def fill_lived_in(db: Sandbox, tmp_path: Path) -> dict[str, Any]:
    """Fill a notebook through the real features; returns handles the assertions need."""
    facts: dict[str, Any] = {}
    files = documents()
    async with db.connection() as conn, transaction(conn):
        await ingest.create(
            conn,
            SourceCreate(kind="file", title="研究 notes.md", media_type="text/markdown"),
            ("# 研究\n\n" + TEXT + "\n\nSolar panels convert sunlight into electricity.").encode(),
        )
        await ingest.create(
            conn,
            SourceCreate(kind="file", title=None, media_type="application/pdf"),
            files["paper.pdf"],
        )
        note = await ingest.create(
            conn,
            SourceCreate(kind="note", title="Typed 筆記 😀𠮷", media_type="text/markdown"),
            NOTE.encode(),
        )
        first = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        second = await tokens.create(conn, TokenCreate(name="writer", scopes=["read", "write"]))
        facts["tokens"] = [first.token, second.token]
        await schedules.upsert(
            conn, "archive-test", "keepalive", ScheduleSpec(interval_seconds=3600)
        )
    await run_worker(db.registry)
    async with db.connection() as conn, transaction(conn):
        await ingest.edit(conn, note["source"]["id"], NOTE + "\n修訂第二版。", None, "user:test")
    await run_worker(db.registry)
    # A Joplin sync of a few items through the WebDAV gateway.
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://not-local"
    ) as http:
        enabled = await http.post(
            "/api/v1/notebooks/test/joplin/enable", headers={"Authorization": "Bearer test-owner"}
        )
        assert enabled.status_code == 200, enabled.text
        settings = enabled.json()
        auth = httpx.BasicAuth(settings["username"], settings["password"])
        facts["joplin_auth"] = (settings["username"], settings["password"])
        facts["joplin_items"] = {}
        for index in range(3):
            ident = secrets.token_hex(16)
            raw = joplin_note(ident, f"Joplin {index} 筆記", f"第 {index} 則 😀 𠮷 sync body")
            response = await http.put(
                f"/dav/test/{ident}.md",
                content=raw,
                auth=auth,
                headers={"If-None-Match": "JoplinIgnore-42"},
            )
            assert response.status_code in {201, 204}, response.text
            facts["joplin_items"][f"{ident}.md"] = raw
        attachment = await http.post(
            "/api/v1/notebooks/test/notes/attachments",
            headers={"Authorization": "Bearer test-owner"},
            files={"file": ("證據.txt", "附加檔案 😀𠮷".encode(), "text/plain")},
        )
        assert attachment.status_code == 201, attachment.text
        facts["attachment"] = attachment.json()
        attached_note = await http.post(
            "/api/v1/notebooks/test/notes",
            headers={"Authorization": "Bearer test-owner"},
            json={"title": "Attached 附件", "text": f"[證據]({attachment.json()['url']})"},
        )
        assert attached_note.status_code == 202, attached_note.text
    await app.state.token_usage.close()
    for _ in range(50):
        async with db.connection() as conn, transaction(conn):
            if not await projection.batch(conn):
                break
    await run_worker(db.registry)
    # A question answered by the fake model with citations, saved as a note.
    answers = Answers(db.registry, fake_profiles(tmp_path))
    async with db.connection() as conn, transaction(conn):
        thread = await chat.create_thread(conn)
    exchange = await answers.answer(
        await answers.prepare(db.slug, thread.id, MessageRequest(content="Solar panels 臺灣研究"))
    )
    message = exchange.assistant_message
    assert message.citations, "the fake model should cite"
    facts["message_id"] = message.id
    facts["citations"] = [c.model_dump() for c in message.citations]
    await answers.save_note(db.slug, message.id, "user:test")
    # A rendered page uses the actual page pipeline and renderer, with its deterministic model.
    from test_pages import ScriptedPages

    from glm.pages.service import PageAnswers
    from glm.store import pages

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(answers.profiles, "build", lambda _: ScriptedPages())
        page_answers = PageAnswers(answers)
        async with db.connection() as conn, transaction(conn):
            page_thread = await chat.create_thread(conn)
        page = await page_answers.answer(
            await page_answers.prepare(
                db.slug, page_thread.id, MessageRequest(content="Solar panels", format="page")
            )
        )
        assert page.assistant_message.format == "page"
        facts["page_id"] = page.assistant_message.id
        assert page.assistant_message.page is not None
        block = page.assistant_message.page["blocks"][0]["key"]
        async with db.connection() as conn, transaction(conn):
            await pages.feedback(
                conn, page.assistant_message.id, block, "useful", None, "user:test"
            )
    await run_worker(db.registry)
    # Jobs in every state: finished (ingestion above), failed, running and queued.
    async with db.connection() as conn, transaction(conn):
        await jobs.enqueue(conn, "archive.test.fail", {"n": 1}, max_attempts=1)
        await jobs.enqueue(conn, "archive.test.running", {"n": 2})
    async with db.connection() as conn, transaction(conn):
        failing = await jobs.claim(conn, "test-worker", 60, kinds=["archive.test.fail"])
        assert failing is not None
        await jobs.fail(conn, failing, "deliberate failure")
    async with db.connection() as conn, transaction(conn):
        running = await jobs.claim(conn, "test-worker", 600, kinds=["archive.test.running"])
        assert running is not None
        facts["running_job"] = running.id
    async with db.connection() as conn, transaction(conn):
        queued = await ingest.create(
            conn,
            SourceCreate(kind="note", title="Queued 待處理", media_type="text/markdown"),
            "Queued ingestion runs again after a restore. 排隊".encode(),
        )
        facts["queued_job"] = queued["job"].id
        facts["queued_source"] = queued["source"]["id"]
    return facts


def _comparable(value: Any) -> Any:
    if isinstance(value, array.array):
        return ("vector", value.typecode, value.tobytes())
    if isinstance(value, (dict, list)):
        return ("json", json.dumps(value, sort_keys=True, default=str, ensure_ascii=False))
    if isinstance(value, float):
        return ("float", value.hex())
    if isinstance(value, Decimal):
        return ("number", str(value))
    return value


def _handler(cursor: Any, metadata: Any) -> Any:
    if metadata.type_code == oracledb.DB_TYPE_NUMBER:
        return cursor.var(Decimal, arraysize=cursor.arraysize)
    return None


async def table_snapshot(
    conn: Connection, table: str, scn: int | None = None, skip: frozenset[str] = frozenset()
) -> list[tuple[Any, ...]]:
    """All rows of a table read with the driver's own conversions (independent of the codec).

    Time-zone timestamps are compared as text with their zone, since the driver drops zones.
    """
    # Independent full-table verification is bulk work, not a query-deadline assertion.
    # Restore the connection's normal budget before the test exercises product operations.
    with call_limit(conn, OpsSettings().blob_call_seconds):
        return await _table_snapshot(conn, table, scn, skip)


async def _table_snapshot(
    conn: Connection, table: str, scn: int | None, skip: frozenset[str]
) -> list[tuple[Any, ...]]:
    tables = await store.dictionary(conn)
    items = []
    for column in tables[table].columns:
        if column.name in skip:
            continue
        name = identifier(column.name)
        kind = catalog.kind_of(column.data_type)
        if kind == "timestamp_tz":
            items.append(f"to_char({name},'{store.TIMESTAMP_TZ_FORMAT}')")
        elif kind == "date":
            items.append(f"to_char({name},'{store.DATE_FORMAT}')")
        else:
            items.append(name)
    sql = f"select {','.join(items)} from {identifier(table)}"
    binds = {}
    if scn is not None:
        sql += " as of scn :scn"
        binds["scn"] = scn
    with conn.cursor() as cursor:
        cursor.outputtypehandler = _handler
        await cursor.execute(sql, binds)
        found = await cursor.fetchall()
    return sorted((tuple(_comparable(v) for v in row) for row in found), key=repr)


async def data_tables(conn: Connection) -> list[str]:
    tables = await store.dictionary(conn)
    sets = await vector_store.list_sets(conn)
    planned = catalog.plan(
        tables,
        vector_tables={identifier(s.table_name) for s in sets},
        without_credentials=False,
    )
    return [t.name for t in planned]


async def api_client(db: Sandbox) -> tuple[httpx.AsyncClient, Any]:
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://not-local",
        headers={"Authorization": "Bearer test-owner"},
    )
    return http, app


def without_import_origins(snapshot: list[tuple[Any, ...]], index: int) -> list[tuple[Any, ...]]:
    """Ignore only restore-added origin metadata when comparing original notebook fields."""
    result = []
    for row in snapshot:
        kind, encoded = row[index]
        assert kind == "json"
        settings = json.loads(encoded)
        settings.pop("archive_link_origins", None)
        result.append(
            tuple(_comparable(settings) if i == index else value for i, value in enumerate(row))
        )
    return result
