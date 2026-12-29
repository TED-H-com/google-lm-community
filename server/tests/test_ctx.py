"""The context preview is a bounded subset of MCP reads, on real Oracle notebooks."""

import asyncio
import hashlib
import json
import re
from contextlib import AsyncExitStack
from html import unescape as html_unescape
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from archive_support import add_notebook, remove_notebook
from conftest import Sandbox
from markdown_it import MarkdownIt
from pydantic import ValidationError
from starlette.types import Message
from test_api_exposure import BOGUS, OWNER, client_for, unreachable
from test_publish import body, credential, finish
from typer.testing import CliRunner

from glm.api import publisher_gate
from glm.api.routers.ctx import ContextPreviewGate, CtxSettings, _inline
from glm.cli.main import app
from glm.db.lifecycle import initialize
from glm.db.sql import execute, rows, transaction
from glm.dto import SourceCreate, SourcePatch, TokenCreate
from glm.ingest import service
from glm.jobs.worker import Worker
from glm.store import publish_control, sources, tokens

URL = "/ctx/p.md"
LINK = re.compile(r"\(glm://([^/]+)/sources/([A-Z0-9]{26})\?version=(\d+)\)")


def markdown(result: httpx.Response, status: int = 200) -> None:
    assert result.status_code == status, result.text
    assert result.headers["content-type"] == "text/markdown; charset=utf-8"
    assert result.headers["cache-control"] == "private, no-store"
    assert result.headers["vary"] == "Authorization"
    assert result.headers["x-content-type-options"] == "nosniff"
    if result.request.method == "HEAD":
        assert result.content == b""
    elif status == 404:
        assert result.content == b"# Not found\n"


def forbid_auth(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Preview rejection attempted authentication or database work")

    monkeypatch.setattr(publisher_gate, "matches_owner_authorization", forbidden)
    monkeypatch.setattr(tokens, "verify", forbidden)
    for name in ("entries", "pool", "connection", "probe"):
        monkeypatch.setattr(db.registry, name, forbidden)


def test_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GLM_CTX_PREVIEW", raising=False)
    monkeypatch.delenv("GLM_CTX_MAX_BYTES", raising=False)
    settings = CtxSettings()
    assert settings.ctx_preview is False and settings.ctx_max_bytes == 32768
    for size in (4096, 65536):
        monkeypatch.setenv("GLM_CTX_MAX_BYTES", str(size))
        assert CtxSettings().ctx_max_bytes == size
    for size in (4095, 65537):
        monkeypatch.setenv("GLM_CTX_MAX_BYTES", str(size))
        with pytest.raises(ValidationError):
            CtxSettings()


async def test_off_before_auth(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GLM_CTX_PREVIEW", raising=False)
    publisher = await credential(db)
    async with client_for(db) as client:
        forbid_auth(db, monkeypatch)
        for headers in ({}, OWNER, publisher):
            markdown(await client.get(URL, headers=headers), 404)


async def test_off_invalid_limit(raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "false")
    monkeypatch.setenv("GLM_CTX_MAX_BYTES", "broken")
    async with client_for(raw_db) as client:
        forbid_auth(raw_db, monkeypatch)
        markdown(await client.get(URL, headers=OWNER), 404)


@pytest.mark.parametrize("headers", [{}, OWNER], ids=["anonymous", "owner"])
async def test_head_off_before_auth(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "false")
    compare = Mock(wraps=publisher_gate.matches_owner_authorization)
    async with client_for(raw_db) as client:
        forbid_auth(raw_db, monkeypatch)
        monkeypatch.setattr(publisher_gate, "matches_owner_authorization", compare)
        result = await client.head(URL, headers=headers)
        assert compare.call_count == 0
        markdown(result, 404)


@pytest.mark.parametrize("enabled", [False, True])
async def test_method_gate(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, enabled: bool, subtests: pytest.Subtests
) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", str(enabled))
    pub = {"Authorization": "Bearer glmi_refused"}
    async with client_for(raw_db) as client:
        forbid_auth(raw_db, monkeypatch)
        for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"):
            for path in ("/ctx", "/ctx/", "/ctx/P.md", URL):
                if enabled and method in ("GET", "HEAD") and path == URL:
                    continue
                for headers in ({}, pub):
                    with subtests.test(method=method, path=path, publisher=bool(headers)):
                        markdown(await client.request(method, path, headers=headers), 404)
            with subtests.test(method=method, query=True):
                response = await client.request(method, URL + "?flag", headers=pub)
                if enabled:
                    assert response.status_code == 400
                    if method == "HEAD":
                        assert response.content == b""
                    else:
                        assert response.json()["code"] == "query_not_allowed"
                else:
                    markdown(response, 404)


async def test_head_context(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with client_for(db) as client:
        sid = await publish(client, db, await publisher(db), "head")
        result = await client.head(URL, headers=OWNER)
        markdown(result)
        [record] = await audit_rows(db)
        assert record["source_ids"] == [sid]
        page = await client.get(URL, headers=OWNER)
        assert result.headers["content-length"] == str(len(page.content))


async def test_bare_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    async def receive() -> Message:
        return {"type": "http.request"}

    async def unexpected(*args: Any) -> None:
        pytest.fail("Bare query reached authentication")

    await ContextPreviewGate(unexpected)(
        {
            "type": "http",
            "method": "GET",
            "path": URL,
            "raw_path": b"/ctx/p.md?",
            "query_string": b"",
        },
        receive,
        send,
    )
    assert messages[0]["status"] == 400


def test_inline_bidi_controls() -> None:
    controls = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    assert _inline(f"甲{controls}乙") == "甲乙"


async def test_reject_queries_and_bad_slugs(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    publisher = await credential(db)
    async with client_for(db) as client:
        forbid_auth(db, monkeypatch)
        for query in ("?flag", "?token=refused", "?sig=refused&expires=0"):
            for headers in ({}, publisher):
                result = await client.get(URL + query, headers=headers)
                assert result.status_code == 400
                assert result.json()["code"] == "query_not_allowed"
                assert "refused" not in result.text
                assert result.headers["cache-control"] == "private, no-store"
                assert result.headers["vary"] == "Authorization"
                assert result.headers["x-content-type-options"] == "nosniff"
        for slug in ("", "P", "-p", "a_b", "x.y", "a/b", "a%0A", "甲", "x" * 64):
            markdown(await client.get(f"/ctx/{slug}.md", headers=OWNER), 404)


async def test_web_fallback(db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = tmp_path / "dist"
    (dist / "ctx").mkdir(parents=True)
    (dist / "index.html").write_text("web index")
    (dist / "ctx" / "p.md").write_text("static file")
    monkeypatch.setenv("GLM_WEB_DIST", str(dist))
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with client_for(db) as client:
        assert (await client.get("/unknown")).text == "web index"
        assert (await client.get(URL)).status_code == 401
        markdown(await client.get(URL, headers=OWNER), 404)
        markdown(await client.get("/ctx/missing"), 404)
        assert (await client.head(URL)).status_code == 401
        for path in ("/ctx", "/ctx/missing"):
            assert (await client.head(path)).status_code == 404


async def test_bearer_only(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "1")
    publisher = await credential(db)
    async with db.connection() as conn, transaction(conn):
        expired = await tokens.create(conn, TokenCreate(name="expired", scopes=["read"]))
        await execute(
            conn,
            "update access_tokens set expires_at=systimestamp-1 where id=:id",
            {"id": expired.record.id},
        )
        writer = await tokens.create(conn, TokenCreate(name="writer", scopes=["write"]))
    async with client_for(db) as client:
        for headers in (
            {},
            BOGUS,
            {"Authorization": "Basic invalid"},
            {"Authorization": "Bearer " + tokens.mint().token},
            {"Authorization": "Bearer " + expired.token},
        ):
            result = await client.get(URL, headers=headers)
            assert result.status_code == 401 and result.headers["www-authenticate"] == "Bearer"
        assert (await client.get(URL, headers=publisher)).status_code == 403
        markdown(await client.get(URL, headers={"Authorization": "Bearer " + writer.token}), 404)
        db.registry.settings.auth_disabled = True
        assert (await client.get(URL)).status_code == 401
        assert (await client.get(URL, headers=BOGUS)).status_code == 401

    assert not await audit_rows(db)


async def audit_rows(db: Sandbox) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        return await rows(conn, "select * from read_audit where surface='ctx' order by created_at")


async def publisher(db: Sandbox) -> dict[str, str]:
    headers = await credential(db)
    async with db.connection() as conn, transaction(conn):
        await publish_control.configure(conn, "curator", None, "user:owner", can_attest=True)
    return headers


async def publish(
    client: httpx.AsyncClient,
    db: Sandbox,
    headers: dict[str, str],
    key: str,
    project: Any = "p",
    **changes: Any,
) -> str:
    declaration = body(
        text=f"Text for {key}",
        title=f"Title for {key}",
        provenance="derived",
        approved=True,
        producer_metadata={"project": project},
    )
    result = await client.put(
        f"/api/v1/notebooks/{db.slug}/publish/documents/{key}",
        headers=headers,
        json=declaration | changes,
    )
    assert result.status_code == 202, result.text
    return await finish(db, result.json()["receipt"])


async def test_context_audit(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    trace = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    async with client_for(db) as client:
        sid = await publish(client, db, await publisher(db), "audit")
        markdown(await client.get(URL, headers={**OWNER, "traceparent": trace}))
        markdown(
            await client.get("/ctx/none.md", headers={**OWNER, "traceparent": trace.upper()}), 404
        )
    records = await audit_rows(db)
    assert [(r["outcome"], r["source_ids"], r["traceparent"]) for r in records] == [
        ("ok", [sid], trace),
        ("not_found", [], None),
    ]
    for row in records:
        assert row["operation"] == "ctx" and row["principal"] == "owner"
        assert row["client_name_unverified"] is row["protocol_version"] is None
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    result = await asyncio.to_thread(CliRunner().invoke, app, ["audit", "reads", db.slug])
    assert result.exit_code == 0 and f"ctx ctx ok 1 {sid}" in result.stdout


async def test_context_audit_failure(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with client_for(db) as client:
        await publish(client, db, await publisher(db), "private")
        async with db.connection() as conn:
            await execute(
                conn,
                """create trigger refuse_audit before insert on read_audit
                begin raise_application_error(-20010, 'private_audit_detail'); end;""",
            )
        result = await client.get(URL, headers=OWNER)
        markdown(result, 503)
        assert result.content == b"# Temporarily unavailable\n"
        assert "private_audit_detail" not in caplog.text


async def test_markdown_escaping_and_unicode(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    attack = "x](https://bad.test)\n# [link](url) <script> `code`"
    # Put an astral character across the CLOB read boundary after a long whitespace run.
    text = (attack + "\n\n段落").ljust(2047) + "😀臺" * 144
    async with client_for(db) as client:
        sid = await publish(client, db, await publisher(db), "unsafe", title=attack, text=text)
        result = await client.get(URL, headers=OWNER)
        markdown(result)
        assert result.text.count("\n- [") == 1
        assert "<script>" not in result.text and r"\]\(" in result.text and r"\#" in result.text
        rendered = MarkdownIt().render(result.text)
        assert rendered.count("<a ") == 1 and f"glm://test/sources/{sid}" in rendered
        assert rendered.count("<h1>") == rendered.count("<h2>") == 1
        assert "<script>" not in rendered and "&lt;script&gt;" in rendered
        line = " ".join(text.split())[:279] + "…"
        assert html_unescape(rendered).count(line) == 1


async def check_mcp(
    client: httpx.AsyncClient, headers: dict[str, str], page: httpx.Response
) -> None:
    links = LINK.findall(page.text)
    assert links and len(links) == page.text.count("glm://")
    for slug, sid, version in links:
        result = await client.post(
            "/mcp",
            headers={
                **headers,
                "Host": "127.0.0.1:8000",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "read_source",
                    "arguments": {"notebook": slug, "source_id": sid, "version": int(version)},
                },
            },
        )
        assert result.status_code == 200
        data = next(line[6:] for line in result.text.splitlines() if line.startswith("data: "))
        read = json.loads(data)["result"]["structuredContent"]
        assert (read["source_id"], read["version"]) == (sid, int(version))
        assert read["provenance"] == "derived" and read["approved"] is True
        assert read["text"] in page.text


async def test_shared_selection_mcp_and_revocation(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with AsyncExitStack() as stack:
        other = []
        for slug in ("second", "third"):
            notebook, name = await add_notebook(db, slug, monkeypatch)
            stack.push_async_callback(remove_notebook, db, slug, name)
            await initialize(db.registry, slug, slug, "fake")
            other.append(notebook)
        second, third = other
        client = await stack.enter_async_context(client_for(db))
        a, b, c = await publisher(db), await publisher(second), await publisher(third)
        visible = await publish(client, db, a, "approved")
        await publish(client, db, a, "draft", approved=False)
        await publish(client, db, a, "old")
        await publish(client, db, a, "old", expected_version=1, text="Unreviewed", approved=False)
        await publish(client, db, a, "original", provenance="original", approved=False)
        q = await publish(client, second, b, "other", project="q")
        private = await publish(client, third, c, "private")

        token = tokens.mint()
        for notebook in (db, second):
            async with notebook.connection() as conn, transaction(conn):
                await tokens.insert_grant(
                    conn,
                    token_id=token.id,
                    token_hash=token.token_hash,
                    kind=token.kind,
                    value=TokenCreate(name="reader", scopes=["read"]),
                )
        headers = {"Authorization": "Bearer " + token.token}
        page = await client.get(URL, headers=headers)
        markdown(page)
        for notebook, outcome, ids in ((db, "ok", [visible]), (second, "not_found", [])):
            [record] = await audit_rows(notebook)
            assert record["token_id"] == token.id and record["token_name"] == "reader"
            assert record["outcome"] == outcome and record["source_ids"] == ids
        assert not await audit_rows(third)
        digest = hashlib.sha256(b"Text for approved").hexdigest()[:16]
        assert re.fullmatch(
            r"# p\n\n> Approved, curated context from google-lm\. Read-only\. "
            r"Generated \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\. Cite by source and version\.\n\n"
            r"## test\n\n- \[Title for approved\]\(glm://test/sources/"
            rf"{visible}\?version=1\): Text for approved \(doc_key `approved`, version 1, "
            rf"sha256 `{digest}`, updated \d{{4}}-\d\d-\d\d\)\n",
            page.text,
        )
        await check_mcp(client, headers, page)
        owner = await client.get(URL, headers=OWNER)
        markdown(owner)
        assert LINK.findall(owner.text) == [("test", visible, "1"), ("third", private, "1")]
        markdown(await client.get("/ctx/unknown.md", headers=headers), 404)
        assert LINK.findall((await client.get("/ctx/q.md", headers=headers)).text) == [
            ("second", q, "1")
        ]
        await publish(client, second, b, "other", expected_version=1, text="Review complete")
        page = await client.get(URL, headers=headers)
        assert LINK.findall(page.text) == [("second", q, "2"), ("test", visible, "1")]
        await check_mcp(client, headers, page)
        # Leave the grant valid, but make the second notebook fail its readiness check.
        async with second.connection() as conn, transaction(conn):
            await execute(conn, "update schema_migrations set checksum='pending' where version=1")
        db.registry.invalidate(second.slug)
        partial = await client.get(URL, headers=headers)
        assert LINK.findall(partial.text) == [("test", visible, "1")]
        assert "second" not in partial.text and "unchecked" not in partial.text.lower()
        for notebook in (db, second):
            async with notebook.connection() as conn, transaction(conn):
                await tokens.revoke(conn, token.id)
        denied = await client.get(URL, headers=headers)
        assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"


async def test_visibility_and_unchecked_count(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with client_for(db) as client:
        pub = await publisher(db)
        sid = await publish(client, db, pub, "active")
        await publish(client, db, pub, "array", project=["p"])
        await publish(client, db, pub, "numeric", project=123)
        async with db.connection() as conn, transaction(conn):
            agent = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        headers = {"Authorization": "Bearer " + agent.token}
        # An approved ordinary note cannot become a publisher document via metadata.
        async with db.connection() as conn, transaction(conn):
            native = await service.create(
                conn,
                SourceCreate(
                    kind="note",
                    title="Local",
                    provenance="derived",
                    media_type="text/markdown",
                    metadata={"producer_metadata": {"project": "p"}},
                ),
                b"Ordinary note",
            )
        worker = Worker(db.registry)
        await worker.tick()
        await worker.drain()
        async with db.connection() as conn, transaction(conn):
            await sources.set_approval(conn, native["source"]["id"], 1, "user:owner", "owner")
            ordinary = await sources.get(conn, native["source"]["id"])
            assert ordinary and ordinary.approved and ordinary.status == "ready"
        marker = unreachable(db)
        page = await client.get(URL, headers=headers)
        markdown(page)
        assert LINK.findall(page.text) == [("test", sid, "1")]
        assert page.text.endswith("\n> Unchecked notebooks: 1\n")
        assert "offline" not in page.text and marker not in page.text
        markdown(await client.get("/ctx/123.md", headers=headers), 404)
        async with db.connection() as conn, transaction(conn):
            await sources.set_status(conn, sid, "pending")
        markdown(await client.get(URL, headers=headers), 404)
        async with db.connection() as conn, transaction(conn):
            await sources.set_status(conn, sid, "ready")
            await sources.update(conn, sid, SourcePatch(enabled=False))
        markdown(await client.get(URL, headers=headers), 404)


async def test_order_and_byte_limit(db: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CTX_PREVIEW", "true")
    async with AsyncExitStack() as stack:
        last, name = await add_notebook(db, "z", monkeypatch)
        stack.push_async_callback(remove_notebook, db, "z", name)
        await initialize(db.registry, last.slug, last.slug, "fake")
        client = await stack.enter_async_context(client_for(db))
        pub = await publisher(db)
        text = "😀" * 280
        ids = [await publish(client, db, pub, f"item{i}", text=text) for i in range(9)]
        await publish(client, db, pub, "hidden", approved=False)
        final = await publish(client, last, await publisher(last), "last")
        async with db.connection() as conn, transaction(conn):
            await execute(conn, "update sources set updated_at=systimestamp")
            await execute(
                conn, "update sources set updated_at=systimestamp+1 where id=:id", {"id": ids[-1]}
            )
        page = await client.get(URL, headers=OWNER)
        markdown(page)
        ordered = [ids[-1], *sorted(ids[:-1]), final]
        assert [sid for _, sid, _ in LINK.findall(page.text)] == ordered
        assert page.text.count(text) == len(ids)
        # Exact fit, a short final section, and a full prefix with no room for the marker.
        prefix_bytes = page.content.index(b"\n## z\n")
        for n, cap in enumerate((4096, len(page.content), len(page.content) - 1, prefix_bytes), 2):
            monkeypatch.setenv("GLM_CTX_MAX_BYTES", str(cap))
            result = await client.get(URL, headers=OWNER)
            markdown(result)
            assert len(result.content) <= cap
            shown = [sid for _, sid, _ in LINK.findall(result.text)]
            assert shown and shown == ordered[: len(shown)]
            if cap == prefix_bytes:
                assert len(shown) == len(ids) - 1
            if cap == len(page.content):
                assert shown == ordered and "more;" not in result.text
            else:
                assert "## z" not in result.text and "�" not in result.text
                assert result.text.endswith(
                    f"- … {len(ordered) - len(shown)} more; use MCP search.\n"
                )

            for notebook in (db, last):
                records = await audit_rows(notebook)
                assert len(records) == n
                assert records[-1]["outcome"] == "ok"
                assert records[-1]["source_ids"] == [
                    sid for slug, sid, _ in LINK.findall(result.text) if slug == notebook.slug
                ]
