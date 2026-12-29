"""Real-Oracle tests for holder notebook discovery, sign-in selection and protocol adapters."""

import secrets
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args, present
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp_support import drop_own_schema
from pydantic import SecretStr
from test_answer_disconnect import listening
from test_api_exposure import OWNER
from test_mcp_availability import Blackhole, blackhole  # noqa: F401

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.browser.session import COOKIE, HEADER, Claims
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import one, transaction
from glm.dto import SourceCreate, now
from glm.ingest.service import create
from glm.jobs.worker import Worker
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.mcp import auth as mcp_auth
from glm.store import tokens


@pytest.fixture
async def three_notebooks(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Sandbox, Path]]:
    models_path = tmp_path / "models.toml"
    models_path.write_text(
        '[profiles.fake]\nprovider="fake"\nmodel="deterministic"\n'
        '[defaults]\nchat="fake"\nfast="fake"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(models_path))
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False

    users: list[str] = []
    extra_toml = ""
    for slug in ("second", "third"):
        username = "GLMT_" + secrets.token_hex(12).upper()
        pw_env = f"GLM_PW_{slug.upper()}_" + secrets.token_hex(6).upper()
        monkeypatch.setenv(pw_env, secrets.token_urlsafe(32))
        cfg = DatabaseConfig(dsn=admin_args()["dsn"], user=username, password_env=pw_env)
        await bootstrap(cfg, admin_args()["user"], admin_args()["password"])
        users.append(username)
        extra_toml += (
            f'\n[databases.{slug}]\ndsn = "{cfg.dsn}"\nuser = "{username}"\n'
            f'password_env = "{pw_env}"\nquota_gb = 20\n'
        )

    original = db.path.read_text()
    try:
        db.path.write_text(original + extra_toml)
        await initialize(db.registry, "second", "Second Notebook", "fake")
        await initialize(db.registry, "third", "Third Notebook", "fake")
        yield db, models_path
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()
        for username in users:
            await drop_own_schema(username)


async def test_me_notebooks_statement_count_isolation_and_silent_handling(
    three_notebooks: tuple[Sandbox, Path],
    blackhole: Blackhole,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _ = three_notebooks
    silent_dsn, _ = blackhole
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            exp = (now() + timedelta(days=5)).isoformat()
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "mixed-agent",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"], "expires_at": exp},
                        {"notebook": "second", "scopes": ["write", "joplin"], "expires_at": exp},
                    ],
                },
            )
            assert created.status_code == 201
            secret = created.json()["token"]
            token_id = created.json()["id"]

            # Warm all three notebook pools and readiness caches first.
            for slug in ("test", "second", "third"):
                await db.registry.probe(slug)

            # Statement count for GET /api/v1/me/notebooks on warm connections:
            # exactly 1 SELECT per notebook (3 total for 3 configured notebooks).
            original_exec = oracledb.AsyncCursor.execute
            calls: list[str] = []

            async def counted(cursor, statement, *args, **kwargs):
                calls.append(" ".join(statement.split()))
                return await original_exec(cursor, statement, *args, **kwargs)

            monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
            resp = await client.get(
                "/api/v1/me/notebooks", headers={"Authorization": f"Bearer {secret}"}
            )
            monkeypatch.setattr(oracledb.AsyncCursor, "execute", original_exec)

            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            assert len(calls) == 3
            assert all(stmt.lower().startswith("select ") for stmt in calls)

            body = resp.json()
            assert body["next_cursor"] is None
            assert body["unchecked"] == 0
            # Sorted by slug: "second" before "test"; "third" is never leaked.
            assert [item["slug"] for item in body["items"]] == ["second", "test"]
            assert body["items"][0]["scopes"] == ["write", "joplin"]
            assert body["items"][0]["expires_at"] is not None
            assert body["items"][1]["scopes"] == ["read"]
            assert body["items"][1]["expires_at"] is not None

            # Both granted notebooks get their deferred last_used_at touch.
            await app.state.token_usage.drain()
            for slug in ("second", "test"):
                async with db.registry.connection(slug) as conn:
                    row = present(
                        await one(
                            conn,
                            "select last_used_at from access_tokens where id=:id",
                            {"id": token_id},
                        )
                    )
                    assert row["last_used_at"] is not None, slug

            # Owner token returns all configured notebooks with 0 SQL statements.
            calls.clear()
            monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
            owner_resp = await client.get("/api/v1/me/notebooks", headers=OWNER)
            monkeypatch.setattr(oracledb.AsyncCursor, "execute", original_exec)
            assert owner_resp.status_code == 200
            assert len(calls) == 0
            assert [item["slug"] for item in owner_resp.json()["items"]] == [
                "second",
                "test",
                "third",
            ]
            assert owner_resp.json()["unchecked"] == 0

            # Reject missing, malformed, unknown, publisher glmi_, and cookie-only callers.
            pub = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "kind": "publisher",
                    "name": "pub",
                    "grants": [{"notebook": "test", "scopes": ["ingest"], "producer": "curator"}],
                },
            )
            assert pub.status_code == 201
            pub_token = pub.json()["token"]

            cookie = app.state.browser_signer.encode(
                Claims(
                    kind="token",
                    actor=f"token:{token_id}",
                    notebook="test",
                    token_id=token_id,
                    expires=int(now().timestamp()) + 3600,
                )
            )
            for headers in (
                {},
                {"Authorization": "Bearer short"},
                {"Authorization": f"Bearer {'f' * 64}"},
                {"Cookie": f"{COOKIE}={cookie}"},
            ):
                denied = await client.get("/api/v1/me/notebooks", headers=headers)
                assert denied.status_code == 401
                assert denied.headers.get("cache-control") == "no-store"

            pub_denied = await client.get(
                "/api/v1/me/notebooks", headers={"Authorization": f"Bearer {pub_token}"}
            )
            assert pub_denied.status_code == 403
            assert pub_denied.json()["code"] == "insufficient_scope"
            assert pub_denied.headers.get("cache-control") == "no-store"

            # Add a silent blackhole notebook: verified holder sees unchecked == 1 without slug,
            # while an unverified token gets a generic 401.
            monkeypatch.setenv("GLM_SILENT_PW", "unused")
            base_toml = db.path.read_text()
            db.path.write_text(
                base_toml
                + f'\n[databases.silent]\ndsn = "{silent_dsn}"\nuser = "GLM_SILENT"\n'
                + 'password_env = "GLM_SILENT_PW"\n'
            )
            try:
                with_silent = await client.get(
                    "/api/v1/me/notebooks", headers={"Authorization": f"Bearer {secret}"}
                )
                assert with_silent.status_code == 200
                s_body = with_silent.json()
                assert [i["slug"] for i in s_body["items"]] == ["second", "test"]
                assert s_body["unchecked"] == 1
                assert "silent" not in with_silent.text

                unverified = await client.get(
                    "/api/v1/me/notebooks", headers={"Authorization": f"Bearer {'e' * 64}"}
                )
                assert unverified.status_code == 401
                assert "silent" not in unverified.text
            finally:
                db.path.write_text(base_toml)
                await db.registry.entries()
    finally:
        await app.state.token_usage.close()


async def test_scopes_stay_local_across_rest_dav_openai_and_mcp(
    three_notebooks: tuple[Sandbox, Path],
) -> None:
    db, models_path = three_notebooks
    async with db.registry.connection("test") as conn, transaction(conn):
        await create(
            conn,
            SourceCreate(kind="text", title="Test Doc", media_type="text/markdown"),
            "太陽能板使用日光發電。Solar energy in test.".encode(),
        )
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()

    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    try:
        async with listening(app) as port:
            url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=url, timeout=30) as client:
                # Mint one secret with read in `test`, write+joplin in `second`, nothing in `third`.
                created = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "scoped-agent",
                        "grants": [
                            {"notebook": "test", "scopes": ["read"]},
                            {"notebook": "second", "scopes": ["write", "joplin"]},
                        ],
                    },
                )
                assert created.status_code == 201
                secret = created.json()["token"]
                token_id = created.json()["id"]
                auth_headers = {"Authorization": f"Bearer {secret}"}

                # REST: `test` allows read, rejects write (403); `second` allows write,
                # rejects read (403); `third` rejects with 401.
                assert (
                    await client.get("/api/v1/notebooks/test", headers=auth_headers)
                ).status_code == 200
                assert (
                    await client.post(
                        "/api/v1/notebooks/test/notes",
                        headers=auth_headers,
                        json={"title": "Denied", "text": "No write in test"},
                    )
                ).status_code == 403
                assert (
                    await client.get("/api/v1/notebooks/second", headers=auth_headers)
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/v1/notebooks/second/notes",
                        headers=auth_headers,
                        json={"title": "Allowed", "text": "Write in second"},
                    )
                ).status_code in (200, 201, 202)
                assert (
                    await client.get("/api/v1/notebooks/third", headers=auth_headers)
                ).status_code == 401

                # Joplin WebDAV: `second` has joplin, `test` lacks joplin (403), `third` fails 401.
                for slug in ("test", "second"):
                    en = await client.post(f"/api/v1/notebooks/{slug}/joplin/enable", headers=OWNER)
                    assert en.status_code == 200
                dav_second = await client.request(
                    "PROPFIND",
                    "/dav/second/",
                    auth=("token", secret),
                    headers={"Depth": "0"},
                )
                assert dav_second.status_code == 207
                dav_test = await client.request(
                    "PROPFIND",
                    "/dav/test/",
                    auth=("token", secret),
                    headers={"Depth": "0"},
                )
                assert dav_test.status_code == 403
                dav_third = await client.request(
                    "PROPFIND",
                    "/dav/third/",
                    auth=("token", secret),
                    headers={"Depth": "0"},
                )
                assert dav_third.status_code == 401

                # OpenAI /v1/models: lists only readable grants (`test`), never `second` or `third`.
                # Clear last_used_at in second to verify /v1/models skips non-readable grants.
                async with db.registry.connection("second") as conn, transaction(conn):
                    await conn.cursor().execute(
                        "update access_tokens set last_used_at=null where id=:id",
                        {"id": token_id},
                    )
                models_resp = await client.get("/v1/models", headers=auth_headers)
                assert models_resp.status_code == 200
                model_ids = {m["id"] for m in models_resp.json()["data"]}
                assert model_ids == {"test", "test:fake"}
                await app.state.token_usage.drain()
                async with db.registry.connection("second") as conn:
                    row_b = present(
                        await one(
                            conn,
                            "select last_used_at from access_tokens where id=:id",
                            {"id": token_id},
                        )
                    )
                    assert row_b["last_used_at"] is None

                # OpenAI /v1/chat/completions: `test` 200, `second` 403, `third` 401.
                chat_test = await client.post(
                    "/v1/chat/completions",
                    headers=auth_headers,
                    json={
                        "model": "test",
                        "messages": [{"role": "user", "content": "太陽能板"}],
                    },
                )
                assert chat_test.status_code == 200
                chat_second = await client.post(
                    "/v1/chat/completions",
                    headers=auth_headers,
                    json={
                        "model": "second",
                        "messages": [{"role": "user", "content": "太陽能板"}],
                    },
                )
                assert chat_second.status_code == 403
                chat_third = await client.post(
                    "/v1/chat/completions",
                    headers=auth_headers,
                    json={
                        "model": "third",
                        "messages": [{"role": "user", "content": "太陽能板"}],
                    },
                )
                assert chat_third.status_code == 401

                # Write-only token across all grants gets empty /v1/models list (still 200).
                wo_created = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "write-only-agent",
                        "grants": [{"notebook": "second", "scopes": ["write"]}],
                    },
                )
                assert wo_created.status_code == 201
                wo_models = await client.get(
                    "/v1/models", headers={"Authorization": f"Bearer {wo_created.json()['token']}"}
                )
                assert wo_models.status_code == 200
                assert wo_models.json()["data"] == []

            # Global /mcp: list_notebooks returns `notebooks`, `unchecked`, and `unchecked_count`.
            async with httpx.AsyncClient(headers=auth_headers, timeout=30) as mcp_http:
                async with streamable_http_client(url + "/mcp", http_client=mcp_http) as (
                    read_s,
                    write_s,
                    _,
                ):
                    async with ClientSession(
                        read_s,
                        write_s,
                        client_info=types.Implementation(name="holder-test", version="1"),
                    ) as session:
                        await session.initialize()
                        listing = await session.call_tool("list_notebooks", {})
                        assert not listing.isError
                        sc = listing.structuredContent
                        assert sc is not None
                        assert [nb["slug"] for nb in sc["notebooks"]] == ["second", "test"]
                        assert sc["unchecked"] is None
                        assert sc["unchecked_count"] == 0

                        # Read tool on `test` succeeds; on `second` (write-only) and `third` fails.
                        s_test = await session.call_tool(
                            "search", {"notebook": "test", "query": "太陽能板"}
                        )
                        assert not s_test.isError
                        s_second = await session.call_tool(
                            "search", {"notebook": "second", "query": "太陽能板"}
                        )
                        assert s_second.isError
                        s_third = await session.call_tool(
                            "search", {"notebook": "third", "query": "太陽能板"}
                        )
                        assert s_third.isError

                        # Write tool on `second` succeeds; on `test` (read-only) fails.
                        w_second = await session.call_tool(
                            "add_note",
                            {"notebook": "second", "title": "MCP Note", "body": "Allowed"},
                        )
                        assert not w_second.isError
                        w_test = await session.call_tool(
                            "add_note",
                            {"notebook": "test", "title": "MCP Note", "body": "Denied"},
                        )
                        assert w_test.isError
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_browser_session_selection_and_single_notebook_revocation(
    three_notebooks: tuple[Sandbox, Path],
) -> None:
    db, _ = three_notebooks
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://test",
            headers={HEADER: "1"},
        ) as client:
            created = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "browser-agent",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "second", "scopes": ["read", "write"]},
                    ],
                },
            )
            assert created.status_code == 201
            secret = created.json()["token"]
            token_id = created.json()["id"]

            # 1. Without `notebook`, selects first verified ready slug in sorted order ("second").
            res_default = await client.post("/api/v1/session", json={"token": secret})
            assert res_default.status_code == 200
            assert res_default.json()["notebook"] == "second"
            assert res_default.json()["scopes"] == ["read", "write"]
            assert (await client.get("/api/v1/session")).json()["notebook"] == "second"
            assert (await client.get("/api/v1/notebooks/second")).status_code == 200
            # Cookie is bound to `second` and cannot read `test`.
            assert (await client.get("/api/v1/notebooks/test")).status_code == 401

            # 2. With `notebook="test"`, selects `test` and binds cookie to `test`.
            res_test = await client.post(
                "/api/v1/session", json={"token": secret, "notebook": "test"}
            )
            assert res_test.status_code == 200
            assert res_test.json()["notebook"] == "test"
            assert res_test.json()["scopes"] == ["read"]
            assert (await client.get("/api/v1/notebooks/test")).status_code == 200
            assert (await client.get("/api/v1/notebooks/second")).status_code == 401

            # 3. With ungranted `third` or nonexistent `unknown`, returns generic 401.
            for bad_slug in ("third", "unknown"):
                bad_res = await client.post(
                    "/api/v1/session", json={"token": secret, "notebook": bad_slug}
                )
                assert bad_res.status_code == 401
                assert bad_res.json()["detail"] == "Invalid or expired access token"

            # 4. Revoking the grant in `test` invalidates the `test` cookie on the next request,
            # while bearer access to `second` remains valid.
            async with db.registry.connection("test") as conn, transaction(conn):
                await tokens.revoke(conn, token_id)
            assert (await client.get("/api/v1/notebooks/test")).status_code == 401
            assert (await client.get("/api/v1/session")).json()["authenticated"] is False

            # Signing in without `notebook` now falls back to remaining verified grant (`second`).
            res_remaining = await client.post("/api/v1/session", json={"token": secret})
            assert res_remaining.status_code == 200
            assert res_remaining.json()["notebook"] == "second"
            assert (
                await client.get(
                    "/api/v1/notebooks/second", headers={"Authorization": f"Bearer {secret}"}
                )
            ).status_code == 200
    finally:
        await app.state.token_usage.close()


async def test_x1_unreadable_password_file_is_unreachable_notebook(
    three_notebooks: tuple[Sandbox, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import json

    from glm.db.registry import SecretFileDecodeError

    db, models_path = three_notebooks
    bad_pw = tmp_path / "bad-password"
    bad_pw.write_bytes(b"\xff")
    bad_wallet_pw = tmp_path / "bad-wallet-password"
    bad_wallet_pw.write_bytes(b"\xfe\xff")

    assert issubclass(SecretFileDecodeError, OSError)

    # Direct check on DatabaseConfig.secret() and connect_args()
    cfg_pw = DatabaseConfig(dsn="127.0.0.1:1/FREEPDB1", user="u", password_file=str(bad_pw))
    with pytest.raises(SecretFileDecodeError) as exc_pw:
        cfg_pw.secret()
    assert not isinstance(exc_pw.value, ValueError)
    assert "password_file" in str(exc_pw.value)
    assert str(bad_pw) not in str(exc_pw.value)
    assert "0xff" not in str(exc_pw.value) and "can't decode" not in str(exc_pw.value)

    cfg_wallet = DatabaseConfig(
        dsn="127.0.0.1:1/FREEPDB1",
        user="u",
        password=SecretStr("ok"),
        wallet_dir=str(tmp_path),
        wallet_password_file=str(bad_wallet_pw),
    )
    with pytest.raises(SecretFileDecodeError) as exc_wallet:
        cfg_wallet.connect_args()
    assert not isinstance(exc_wallet.value, ValueError)
    assert "wallet_password_file" in str(exc_wallet.value)
    assert str(bad_wallet_pw) not in str(exc_wallet.value)
    assert "0xfe" not in str(exc_wallet.value) and "can't decode" not in str(exc_wallet.value)

    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    base_toml = db.path.read_text()
    try:
        async with listening(app) as port:
            url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=url, timeout=30) as client:
                created = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "x1-holder",
                        "grants": [{"notebook": "test", "scopes": ["read"]}],
                    },
                )
                assert created.status_code == 201
                secret = created.json()["token"]
                holder = {"Authorization": f"Bearer {secret}", HEADER: "1"}

                db.path.write_text(
                    base_toml
                    + '\n[databases.ungranted]\ndsn = "127.0.0.1:1/FREEPDB1"\n'
                    + f'user = "UNUSED"\npassword_file = {json.dumps(str(bad_pw))}\n'
                )

                # Discovery, search, sign-in, /v1/models and MCP all succeed; bad DB is unchecked.
                r_me = await client.get("/api/v1/me/notebooks", headers=holder)
                assert r_me.status_code == 200, r_me.text
                assert [i["slug"] for i in r_me.json()["items"]] == ["test"]
                assert r_me.json()["unchecked"] == 1
                assert "can't decode" not in r_me.text and "0xff" not in r_me.text

                r_search = await client.post(
                    "/api/v1/search", headers=holder, json={"query": "x", "notebooks": []}
                )
                assert r_search.status_code == 200, r_search.text
                assert r_search.json()["unchecked"] == 1
                assert "can't decode" not in r_search.text and "0xff" not in r_search.text

                r_session = await client.post(
                    "/api/v1/session", headers=holder, json={"token": secret}
                )
                assert r_session.status_code == 200, r_session.text
                assert r_session.json()["notebook"] == "test"
                assert "can't decode" not in r_session.text and "0xff" not in r_session.text
                client.cookies.clear()

                r_models = await client.get("/v1/models", headers=holder)
                assert r_models.status_code == 200, r_models.text
                assert {m["id"] for m in r_models.json()["data"]} == {"test", "test:fake"}
                assert "1 other notebook(s)" in (r_models.json().get("glm_notice") or "")
                assert "can't decode" not in r_models.text and "0xff" not in r_models.text

                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {secret}"}, timeout=30
                ) as mcp_http:
                    async with streamable_http_client(url + "/mcp", http_client=mcp_http) as (
                        read_s,
                        write_s,
                        _,
                    ):
                        async with ClientSession(read_s, write_s) as session:
                            await session.initialize()
                            listing = await session.call_tool("list_notebooks", {})
                            assert not listing.isError
                            assert listing.structuredContent is not None
                            assert listing.structuredContent["unchecked_count"] == 1

                assert "can't decode" not in caplog.text and "0xff" not in caplog.text
    finally:
        db.path.write_text(base_toml)
        await db.registry.entries()
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_r3_usage_recorded_only_for_grants_used(
    three_notebooks: tuple[Sandbox, Path],
) -> None:
    from pydantic import AnyUrl

    db, models_path = three_notebooks
    async with db.registry.connection("test") as conn, transaction(conn):
        s_row = await create(
            conn,
            SourceCreate(kind="text", title="Usage Test Doc", media_type="text/markdown"),
            "太陽能板電池測試。Solar battery test.".encode(),
        )
        source_id = s_row["source"]["id"]
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()

    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))

    async def clear_and_used(
        token_id: str, slugs: tuple[str, ...] = ("test", "second", "third")
    ) -> set[str]:
        await app.state.token_usage.drain()
        used: set[str] = set()
        for slug in slugs:
            async with db.registry.connection(slug) as conn, transaction(conn):
                row = present(
                    await one(
                        conn,
                        "select last_used_at from access_tokens where id=:id",
                        {"id": token_id},
                    )
                )
                if row["last_used_at"] is not None:
                    used.add(slug)
                await conn.cursor().execute(
                    "update access_tokens set last_used_at=null where id=:id",
                    {"id": token_id},
                )
        return used

    try:
        async with listening(app) as port:
            url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=url, timeout=30) as client:
                # 1. Write-only token rejected on POST /api/v1/search with 403 -> no usage recorded.
                wo = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "r3-write-only",
                        "grants": [{"notebook": "test", "scopes": ["write"]}],
                    },
                )
                assert wo.status_code == 201
                wo_id = wo.json()["id"]
                wo_headers = {"Authorization": f"Bearer {wo.json()['token']}"}
                r_403 = await client.post("/api/v1/search", headers=wo_headers, json={"query": "x"})
                assert r_403.status_code == 403
                assert await clear_and_used(wo_id, ("test",)) == set()

                # 2. Multi-grant token: test=[read], second=[read, write], third=[write].
                mg = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "r3-multi",
                        "grants": [
                            {"notebook": "test", "scopes": ["read"]},
                            {"notebook": "second", "scopes": ["read", "write"]},
                            {"notebook": "third", "scopes": ["write"]},
                        ],
                    },
                )
                assert mg.status_code == 201
                mg_id = mg.json()["id"]
                mg_secret = mg.json()["token"]
                mg_headers = {"Authorization": f"Bearer {mg_secret}"}

                # POST /api/v1/search with non-readable filter -> selected is empty -> no usage.
                r_empty = await client.post(
                    "/api/v1/search",
                    headers=mg_headers,
                    json={"query": "太陽能板", "notebooks": ["third"]},
                )
                assert r_empty.status_code == 200
                assert r_empty.json()["notebooks"] == []
                assert await clear_and_used(mg_id) == set()

                # POST /api/v1/search with notebooks=["test"] -> only test is used.
                r_one = await client.post(
                    "/api/v1/search",
                    headers=mg_headers,
                    json={"query": "太陽能板", "notebooks": ["test"]},
                )
                assert r_one.status_code == 200
                assert await clear_and_used(mg_id) == {"test"}

                # POST /api/v1/search with notebooks omitted -> only readable grants (test, second).
                r_all = await client.post(
                    "/api/v1/search",
                    headers=mg_headers,
                    json={"query": "太陽能板"},
                )
                assert r_all.status_code == 200
                assert await clear_and_used(mg_id) == {"test", "second"}

                # GET /v1/models -> only readable grants (test, second).
                r_models = await client.get("/v1/models", headers=mg_headers)
                assert r_models.status_code == 200
                assert await clear_and_used(mg_id) == {"test", "second"}

                # POST /v1/chat/completions: write-required on read-only `test` -> 403 -> no usage.
                r_chat_403 = await client.post(
                    "/v1/chat/completions",
                    headers=mg_headers,
                    json={
                        "model": "test",
                        "user": "ext-user",
                        "messages": [{"role": "user", "content": "太陽能板"}],
                    },
                )
                assert r_chat_403.status_code == 403
                assert await clear_and_used(mg_id) == set()

                # POST /v1/chat/completions on `test` without write requirement -> only `test` used.
                r_chat_ok = await client.post(
                    "/v1/chat/completions",
                    headers=mg_headers,
                    json={
                        "model": "test",
                        "messages": [{"role": "user", "content": "太陽能板"}],
                    },
                )
                assert r_chat_ok.status_code == 200
                assert await clear_and_used(mg_id) == {"test"}

                # MCP operations over /mcp
                async with httpx.AsyncClient(headers=mg_headers, timeout=30) as mcp_http:
                    async with streamable_http_client(url + "/mcp", http_client=mcp_http) as (
                        read_s,
                        write_s,
                        _,
                    ):
                        async with ClientSession(read_s, write_s) as session:
                            # initialize and list methods -> no usage
                            await session.initialize()
                            await session.list_tools()
                            await session.list_resource_templates()
                            await session.list_prompts()
                            assert await clear_and_used(mg_id) == set()

                            # Single-notebook tool call on `test` -> only `test` used
                            info_res = await session.call_tool(
                                "notebook_info", {"notebook": "test"}
                            )
                            assert not info_res.isError
                            assert await clear_and_used(mg_id) == {"test"}

                            # Scope-denied tool call (`add_note` on read-only `test`) -> no usage
                            denied_note = await session.call_tool(
                                "add_note",
                                {"notebook": "test", "title": "No", "body": "Denied"},
                            )
                            assert denied_note.isError
                            assert await clear_and_used(mg_id) == set()

                            # search_notebooks with notebooks=["second"] -> only `second` used
                            sn_one = await session.call_tool(
                                "search_notebooks",
                                {"query": "太陽能板", "notebooks": ["second"]},
                            )
                            assert not sn_one.isError
                            assert await clear_and_used(mg_id) == {"second"}

                            # search_notebooks with notebooks=["third"] (not readable) -> no usage
                            sn_none = await session.call_tool(
                                "search_notebooks",
                                {"query": "太陽能板", "notebooks": ["third"]},
                            )
                            assert not sn_none.isError
                            assert await clear_and_used(mg_id) == set()

                            # read_resource on `test` -> only `test` used
                            res_read = await session.read_resource(
                                AnyUrl(f"glm://test/sources/{source_id}")
                            )
                            assert res_read.contents
                            assert await clear_and_used(mg_id) == {"test"}

                            # get_prompt on `second` -> only `second` used
                            prompt_res = await session.get_prompt(
                                "answer", {"notebook": "second", "question": "太陽能板"}
                            )
                            assert prompt_res.messages
                            assert await clear_and_used(mg_id) == {"second"}

                            # list_notebooks -> all returned grants (`test`, `second`, `third`) used
                            ln_res = await session.call_tool("list_notebooks", {})
                            assert not ln_res.isError
                            assert await clear_and_used(mg_id) == {"test", "second", "third"}

                # Listing routes with ready (`test`), unavailable (`second` = needs_migration),
                # and write-only (`third` = ready or unavailable) grants:
                orig_probe = db.registry.probe

                async def unready_probe(
                    slug: str, *, force: bool = False, include_counts: bool = False
                ):
                    info = await orig_probe(slug, force=force, include_counts=include_counts)
                    if slug in {"second", "third"}:
                        return info.model_copy(
                            update={"state": "needs_migration", "error": "pending migration"}
                        )
                    return info

                with pytest.MonkeyPatch.context() as mp:
                    mp.setattr(db.registry, "probe", unready_probe)
                    r_models_unready = await client.get("/v1/models", headers=mg_headers)
                    assert r_models_unready.status_code == 200
                    models_by_id = {m["id"]: m for m in r_models_unready.json()["data"]}
                    assert set(models_by_id) == {"test", "test:fake", "second"}
                    assert models_by_id["test"]["glm_available"] is True
                    assert models_by_id["second"]["glm_available"] is False
                    assert models_by_id["second"]["glm_state"] == "needs_migration"
                    # `test` (ready readable) and `second` (unavailable readable) appear in
                    # response and record usage; write-only `third` is omitted and records none.
                    assert await clear_and_used(mg_id) == {"test", "second"}

                    async with httpx.AsyncClient(headers=mg_headers, timeout=30) as mcp_http2:
                        async with streamable_http_client(url + "/mcp", http_client=mcp_http2) as (
                            r_s2,
                            w_s2,
                            _,
                        ):
                            async with ClientSession(r_s2, w_s2) as sess2:
                                await sess2.initialize()
                                ln_unready = await sess2.call_tool("list_notebooks", {})
                                assert not ln_unready.isError
                                assert ln_unready.structuredContent is not None
                                listed_states = {
                                    n["slug"]: n["state"]
                                    for n in ln_unready.structuredContent["notebooks"]
                                }
                                assert listed_states == {
                                    "second": "needs_migration",
                                    "test": "ready",
                                    "third": "needs_migration",
                                }
                                assert await clear_and_used(mg_id) == {"test", "second", "third"}

                # Both listings used all three grants. Only the ready notebooks
                # participated in a read, so the second listing added one audit.
                for slug, expected in (("test", 2), ("second", 1), ("third", 1)):
                    async with db.registry.connection(slug) as conn:
                        row = await one(
                            conn,
                            "select count(*) n from read_audit "
                            "where token_id=:id and operation='list_notebooks'",
                            {"id": mg_id},
                        )
                        assert present(row)["n"] == expected
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()
