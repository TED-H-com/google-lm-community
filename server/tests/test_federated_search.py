"""Real-Oracle tests for federated search (`POST /api/v1/search` and MCP `search_notebooks`)."""

import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args, present
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp_support import drop_own_schema
from pydantic import AnyUrl, SecretStr
from test_answer_disconnect import listening
from test_api_exposure import OWNER
from test_mcp_availability import Blackhole, blackhole  # noqa: F401

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.browser.session import COOKIE, Claims
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import execute, one, transaction
from glm.dto import SourceCreate, SourcePatch, now
from glm.ingest import service as ingest
from glm.jobs.worker import Worker
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.mcp import auth as mcp_auth
from glm.retrieve.types import SearchRequest, SearchResult
from glm.store import sources, tokens

TEXT_TEST = (
    "開場白😀𠮷 q\u0301-mark。太陽能板電池儲能系統在陰天維持電網穩定。\n\n"
    "Solar battery storage stabilizes the grid on cloudy days."
)
TEXT_SECOND = (
    "前言😀𠮷 q\u0301-note。太陽能板電池儲能系統可搭配風力發電。\n\n"
    "Solar battery storage pairs with wind generation."
)
TEXT_THIRD = "機密筆記：太陽能板電池儲能系統內部成本分析。Solar battery secret cost."


@pytest.fixture
async def three_search_notebooks(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Sandbox, Path, dict[str, str]]]:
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

        source_ids: dict[str, str] = {}
        async with db.registry.connection("test") as conn, transaction(conn):
            s1 = await ingest.create(
                conn,
                SourceCreate(kind="text", title="能源報告 A", media_type="text/markdown"),
                TEXT_TEST.encode(),
            )
            source_ids["test"] = s1["source"]["id"]
            d1 = await ingest.create(
                conn,
                SourceCreate(
                    kind="note",
                    title="衍生摘要 A",
                    provenance="derived",
                    media_type="text/markdown",
                ),
                (TEXT_TEST + "\n模型整理的太陽能板電池衍生摘要。").encode(),
            )
            source_ids["test_derived"] = d1["source"]["id"]

        async with db.registry.connection("second") as conn, transaction(conn):
            s2 = await ingest.create(
                conn,
                SourceCreate(kind="text", title="能源報告 B", media_type="text/markdown"),
                TEXT_SECOND.encode(),
            )
            source_ids["second"] = s2["source"]["id"]

        async with db.registry.connection("third") as conn, transaction(conn):
            s3 = await ingest.create(
                conn,
                SourceCreate(kind="text", title="機密報告 C", media_type="text/markdown"),
                TEXT_THIRD.encode(),
            )
            source_ids["third"] = s3["source"]["id"]

        worker = Worker(db.registry)
        for _ in range(4):
            if not await worker.tick():
                break
        await worker.drain()
        yield db, models_path, source_ids
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()
        for username in users:
            await drop_own_schema(username)


async def test_federated_search_statement_counts_fusion_citations_and_revocation(
    three_search_notebooks: tuple[Sandbox, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, models_path, source_ids = three_search_notebooks
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    try:
        async with listening(app) as port:
            url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=url, timeout=30) as client:
                # 1. Credential 1: read in `test`, write+joplin in `second`, nothing in `third`.
                c1 = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "reader-a-writer-b",
                        "grants": [
                            {"notebook": "test", "scopes": ["read"]},
                            {"notebook": "second", "scopes": ["write", "joplin"]},
                        ],
                    },
                )
                assert c1.status_code == 201
                token_c1 = c1.json()["token"]

                s_c1 = await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c1}"},
                    json={"query": "太陽能板電池儲能系統"},
                )
                assert s_c1.status_code == 200
                assert s_c1.headers.get("cache-control") == "no-store"
                b_c1 = s_c1.json()
                assert [nb["notebook"] for nb in b_c1["notebooks"]] == ["test"]
                assert {item["notebook"] for item in b_c1["items"]} == {"test"}
                assert all(
                    item["hit"]["source"]["provenance"] == "original" for item in b_c1["items"]
                )

                # 2. Credential 2: read in both `test` and `second`, nothing in `third`.
                c2 = await client.post(
                    "/api/v1/agent-tokens",
                    headers=OWNER,
                    json={
                        "name": "reader-both",
                        "grants": [
                            {"notebook": "test", "scopes": ["read"]},
                            {"notebook": "second", "scopes": ["read"]},
                        ],
                    },
                )
                assert c2.status_code == 201
                token_c2 = c2.json()["token"]
                token_c2_id = c2.json()["id"]

                # Warm all connections and readiness caches first, and drain background usage.
                for slug in ("test", "second", "third"):
                    await db.registry.probe(slug)
                await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    json={"query": "太陽能板電池儲能系統"},
                )
                await app.state.token_usage.drain()

                # Measure SQL statement count on warm notebooks:
                # 3 configured notebooks -> 3 verification SELECTs
                # + 2 readable notebooks * 2 retrieval reads = 7 read statements total.
                original_exec = oracledb.AsyncCursor.execute
                calls: list[str] = []

                async def counted(cursor, statement, *args, **kwargs):
                    stmt = " ".join(statement.split())
                    if not stmt.lower().startswith("update access_tokens set last_used_at"):
                        calls.append(stmt)
                    return await original_exec(cursor, statement, *args, **kwargs)

                monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
                s_c2 = await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    json={"query": "太陽能板電池儲能系統", "k": 10},
                )
                monkeypatch.setattr(oracledb.AsyncCursor, "execute", original_exec)

                assert s_c2.status_code == 200
                # 3 verification SELECTs (1 per notebook) + 2*2 retrieval reads = 7 reads.
                assert len(calls) == 7, calls
                assert all(stmt.lower().startswith(("select ", "with ")) for stmt in calls), calls

                body = s_c2.json()
                assert body["fusion"] == {"rule": "notebook_rrf", "constant": 60}
                assert body["partial"] is False
                assert body["unchecked"] == 0
                assert body["next_cursor"] is None
                assert body["notebooks"] == [
                    {"notebook": "second", "status": "ok", "hits": 1},
                    {"notebook": "test", "status": "ok", "hits": 1},
                ]
                # Equal-rank RRF: rank 1 in `second` and rank 1 in `test` both have
                # fusion_score = round(1/61, 10), and tie-break by slug ("second" < "test").
                assert len(body["items"]) == 2
                assert body["items"][0]["notebook"] == "second"
                assert body["items"][0]["rank"] == 1
                assert body["items"][0]["local_rank"] == 1
                assert body["items"][0]["fusion_score"] == round(1 / 61, 10)
                assert body["items"][1]["notebook"] == "test"
                assert body["items"][1]["rank"] == 2
                assert body["items"][1]["local_rank"] == 1
                assert body["items"][1]["fusion_score"] == round(1 / 61, 10)

                # Deferred usage map touches last_used_at in both `second` and `test`.
                await app.state.token_usage.drain()
                for slug in ("second", "test"):
                    async with db.registry.connection(slug) as conn:
                        row = present(
                            await one(
                                conn,
                                "select last_used_at from access_tokens where id=:id",
                                {"id": token_c2_id},
                            )
                        )
                        assert row["last_used_at"] is not None, slug

                # Verify Unicode code-point citations with mixed zh/en, emoji and combining chars
                # resolve identically via HTTP content slice and MCP read_resource / read_passage.
                expected_texts = {"test": TEXT_TEST, "second": TEXT_SECOND}
                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {token_c2}"}, timeout=30
                ) as mcp_http:
                    async with streamable_http_client(url + "/mcp", http_client=mcp_http) as (
                        read_s,
                        write_s,
                        _,
                    ):
                        async with ClientSession(
                            read_s,
                            write_s,
                            client_info=types.Implementation(name="fed-search", version="1"),
                        ) as session:
                            await session.initialize()
                            tool_names = {t.name for t in (await session.list_tools()).tools}
                            assert "search_notebooks" in tool_names

                            mcp_res = await session.call_tool(
                                "search_notebooks", {"query": "太陽能板電池儲能系統", "k": 10}
                            )
                            assert not mcp_res.isError
                            assert mcp_res.structuredContent == body
                            assert isinstance(mcp_res.content[0], types.TextContent)
                            rendered_text = mcp_res.content[0].text
                            assert "equal-rank RRF" in rendered_text
                            assert "chunk_id" not in rendered_text

                            for item in body["items"]:
                                nb = item["notebook"]
                                chunk = item["hit"]["chunk"]
                                uri = item["citation_uri"]
                                assert uri == (
                                    f"glm://{nb}/passages/{chunk['source_id']}/"
                                    f"{chunk['version']}/{chunk['char_start']}-{chunk['char_end']}"
                                )
                                expected_slice = expected_texts[nb][
                                    chunk["char_start"] : chunk["char_end"]
                                ]
                                assert chunk["text"] == expected_slice

                                # Resolve via HTTP content endpoint
                                http_slice = await client.get(
                                    f"/api/v1/notebooks/{nb}/sources/{chunk['source_id']}/content",
                                    headers={"Authorization": f"Bearer {token_c2}"},
                                    params={
                                        "version": chunk["version"],
                                        "start": chunk["char_start"],
                                        "end": chunk["char_end"],
                                    },
                                )
                                assert http_slice.status_code == 200
                                assert http_slice.json()["text"] == expected_slice

                                # Resolve via MCP resource URI
                                res_read = await session.read_resource(AnyUrl(uri))
                                assert isinstance(res_read.contents[0], types.TextResourceContents)
                                assert (
                                    json.loads(res_read.contents[0].text)["text"] == expected_slice
                                )

                                # Resolve via MCP read_passage tool
                                passage_read = await session.call_tool(
                                    "read_passage",
                                    {
                                        "notebook": nb,
                                        "source_id": chunk["source_id"],
                                        "version": chunk["version"],
                                        "start": chunk["char_start"],
                                        "end": chunk["char_end"],
                                    },
                                )
                                assert not passage_read.isError
                                assert passage_read.structuredContent is not None
                                assert passage_read.structuredContent["text"] == expected_slice

                # Single-notebook /mcp/test does NOT expose search_notebooks.
                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {token_c2}"}, timeout=30
                ) as mcp_single:
                    async with streamable_http_client(
                        url + "/mcp/test", http_client=mcp_single
                    ) as (r_single, w_single, _):
                        async with ClientSession(r_single, w_single) as single_session:
                            await single_session.initialize()
                            single_tools = {
                                t.name for t in (await single_session.list_tools()).tools
                            }
                            assert "search_notebooks" not in single_tools
                            err_call = await single_session.call_tool(
                                "search_notebooks", {"query": "太陽能"}
                            )
                            assert err_call.isError

                # Reprocess `test` source: chunk IDs change, but version-addressed URI resolves.
                saved_test_item = next(i for i in body["items"] if i["notebook"] == "test")
                saved_chunk = saved_test_item["hit"]["chunk"]
                async with db.registry.connection("test") as conn, transaction(conn):
                    await ingest.reprocess(conn, source_ids["test"])
                worker = Worker(db.registry)
                await worker.tick()
                await worker.drain()

                after_reprocess = await client.get(
                    f"/api/v1/notebooks/test/sources/{saved_chunk['source_id']}/content",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    params={
                        "version": saved_chunk["version"],
                        "start": saved_chunk["char_start"],
                        "end": saved_chunk["char_end"],
                    },
                )
                assert after_reprocess.status_code == 200
                assert after_reprocess.json()["text"] == saved_chunk["text"]

                # include_derived=True includes derived note in `test`.
                with_derived = await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    json={"query": "太陽能板電池", "include_derived": True},
                )
                assert with_derived.status_code == 200
                assert any(
                    i["hit"]["source"]["provenance"] == "derived"
                    for i in with_derived.json()["items"]
                )

                # Disabling `second` source excludes its chunks from search.
                async with db.registry.connection("second") as conn, transaction(conn):
                    await sources.update(conn, source_ids["second"], SourcePatch(enabled=False))
                disabled_res = await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    json={"query": "太陽能板電池儲能系統"},
                )
                assert disabled_res.status_code == 200
                assert {i["notebook"] for i in disabled_res.json()["items"]} == {"test"}
                async with db.registry.connection("second") as conn, transaction(conn):
                    await sources.update(conn, source_ids["second"], SourcePatch(enabled=True))

                # Revoking `test` grant takes effect on the very next request!
                async with db.registry.connection("test") as conn, transaction(conn):
                    await tokens.revoke(conn, token_c2_id)
                after_revoke = await client.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token_c2}"},
                    json={"query": "太陽能板電池儲能系統"},
                )
                assert after_revoke.status_code == 200
                assert [nb["notebook"] for nb in after_revoke.json()["notebooks"]] == ["second"]
                assert {i["notebook"] for i in after_revoke.json()["items"]} == {"second"}
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_federated_search_auth_bounds_partial_and_cancellation(
    three_search_notebooks: tuple[Sandbox, Path, dict[str, str]],
    blackhole: Blackhole,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, models_path, _ = three_search_notebooks
    silent_dsn, _ = blackhole
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:
            # Create reader token in `test` + `second`, and a write-only token in `second`.
            reader_resp = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "reader",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "second", "scopes": ["read"]},
                    ],
                },
            )
            assert reader_resp.status_code == 201
            reader_token = reader_resp.json()["token"]
            reader_id = reader_resp.json()["id"]

            writer_resp = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "writer-only",
                    "grants": [{"notebook": "second", "scopes": ["write"]}],
                },
            )
            assert writer_resp.status_code == 201
            writer_token = writer_resp.json()["token"]

            pub_resp = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "kind": "publisher",
                    "name": "pub",
                    "grants": [{"notebook": "test", "scopes": ["ingest"], "producer": "curator"}],
                },
            )
            assert pub_resp.status_code == 201
            pub_token = pub_resp.json()["token"]

            # 1. Missing, malformed, unknown, cookie-only -> 401; write-only / publisher -> 403.
            cookie = app.state.browser_signer.encode(
                Claims(
                    kind="token",
                    actor=f"token:{reader_id}",
                    notebook="test",
                    token_id=reader_id,
                    expires=int(now().timestamp()) + 3600,
                )
            )
            for headers in (
                {},
                {"Authorization": "Bearer invalid"},
                {"Authorization": f"Bearer {'a' * 64}"},
                {"Cookie": f"{COOKIE}={cookie}"},
            ):
                r401 = await client.post(
                    "/api/v1/search", headers=headers, json={"query": "太陽能"}
                )
                assert r401.status_code == 401
                assert r401.headers.get("cache-control") == "no-store"

            r403_writer = await client.post(
                "/api/v1/search",
                headers={"Authorization": f"Bearer {writer_token}"},
                json={"query": "太陽能"},
            )
            assert r403_writer.status_code == 403
            assert r403_writer.json()["code"] == "insufficient_scope"

            r403_pub = await client.post(
                "/api/v1/search",
                headers={"Authorization": f"Bearer {pub_token}"},
                json={"query": "太陽能"},
            )
            assert r403_pub.status_code == 403
            assert r403_pub.json()["code"] == "insufficient_scope"

            # 2. Validation bounds (422): blank query, k out of range, duplicate/>64 notebooks,
            # unknown fields (expand, source_ids, expand_neighbors).
            reader_headers = {"Authorization": f"Bearer {reader_token}"}
            for bad_body in (
                {"query": "   "},
                {"query": "太陽能", "k": 0},
                {"query": "太陽能", "k": 101},
                {"query": "太陽能", "notebooks": ["test", "test"]},
                {"query": "太陽能", "notebooks": [""]},
                {"query": "太陽能", "notebooks": [f"nb-{i}" for i in range(65)]},
                {"query": "太陽能", "expand": True},
                {"query": "太陽能", "source_ids": ["01K00000000000000000000000"]},
                {"query": "太陽能", "expand_neighbors": 1},
            ):
                r422 = await client.post("/api/v1/search", headers=reader_headers, json=bad_body)
                assert r422.status_code == 422, bad_body

            # 3. Intersecting notebooks filter with readable grants:
            # Explicit empty list or only ungranted/unknown notebooks -> empty 200 result.
            for empty_selection in ([], ["third", "unknown"]):
                empty_res = await client.post(
                    "/api/v1/search",
                    headers=reader_headers,
                    json={"query": "太陽能", "notebooks": empty_selection},
                )
                assert empty_res.status_code == 200
                assert empty_res.json()["items"] == []
                assert empty_res.json()["notebooks"] == []
                assert empty_res.json()["partial"] is False

            # 4. Silent blackhole DB during auth increments unchecked and sets partial=True
            # without naming the silent notebook.
            monkeypatch.setenv("GLM_SILENT_PW", "unused")
            base_toml = db.path.read_text()
            db.path.write_text(
                base_toml
                + f'\n[databases.silent]\ndsn = "{silent_dsn}"\nuser = "GLM_SILENT"\n'
                + 'password_env = "GLM_SILENT_PW"\n'
            )
            try:
                with_silent = await client.post(
                    "/api/v1/search",
                    headers=reader_headers,
                    json={"query": "太陽能板電池"},
                )
                assert with_silent.status_code == 200
                s_json = with_silent.json()
                assert s_json["unchecked"] == 1
                assert s_json["partial"] is True
                assert [nb["notebook"] for nb in s_json["notebooks"]] == ["second", "test"]
                assert "silent" not in with_silent.text
            finally:
                db.path.write_text(base_toml)
                await db.registry.entries()

            # 5. Verified notebook failing readiness (needs_migration) reports notebook_unavailable
            # while `test` hits still succeed.
            async with db.registry.connection("second") as conn, transaction(conn):
                await execute(
                    conn,
                    "delete from schema_migrations where version=(select max(version) "
                    "from schema_migrations)",
                )
            db.registry.invalidate("second")
            degraded = await client.post(
                "/api/v1/search",
                headers=reader_headers,
                json={"query": "太陽能板電池"},
            )
            assert degraded.status_code == 200
            d_json = degraded.json()
            assert d_json["partial"] is True
            assert d_json["notebooks"] == [
                {"notebook": "second", "status": "unavailable", "code": "notebook_unavailable"},
                {"notebook": "test", "status": "ok", "hits": 1},
            ]
            assert [i["notebook"] for i in d_json["items"]] == ["test"]

            # Restore `second` migration via initialize.
            await initialize(db.registry, "second", "Second Notebook", "fake")
            db.registry.invalidate("second")

            # 6. Per-notebook retrieval timeout and cancellation cleanup:
            # Make `second` time out while `test` succeeds; verify child task is cancelled & joined.
            orig_search = app.state.answers.search
            second_started = asyncio.Event()
            second_cancelled = asyncio.Event()

            async def slow_second_search(slug: str, req: SearchRequest) -> SearchResult:
                if slug == "second":
                    second_started.set()
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        second_cancelled.set()
                        raise
                return await orig_search(slug, req)

            import glm.retrieve.federated as fed_mod

            monkeypatch.setattr(fed_mod, "NOTEBOOK_DEADLINE_SECONDS", 0.3)
            monkeypatch.setattr(app.state.answers, "search", slow_second_search)
            timed_out = await client.post(
                "/api/v1/search",
                headers=reader_headers,
                json={"query": "太陽能板電池"},
            )
            assert timed_out.status_code == 200
            assert second_started.is_set() and second_cancelled.is_set()
            t_json = timed_out.json()
            assert t_json["partial"] is True
            assert t_json["notebooks"] == [
                {"notebook": "second", "status": "timeout", "code": "search_timeout"},
                {"notebook": "test", "status": "ok", "hits": 1},
            ]
            assert [i["notebook"] for i in t_json["items"]] == ["test"]
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_r2_whole_request_deadline_covers_verification_and_search(
    three_search_notebooks: tuple[Sandbox, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from typing import Any

    from glm import asyncio_tools
    from glm.auth import grants
    from glm.browser.session import HEADER
    from glm.retrieve import federated

    db, models_path, _ = three_search_notebooks
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    grace = 0.15
    search_budget = 3.5
    verify_deadline_budget = 3.1
    upper_bound = search_budget + grace + 5.35
    monkeypatch.setattr(asyncio_tools, "CLEANUP_GRACE_SECONDS", grace, raising=False)

    r2_releases: list[asyncio.Event] = []
    r2_tasks: list[asyncio.Task[Any]] = []

    def _new_release() -> asyncio.Event:
        ev = asyncio.Event()
        r2_releases.append(ev)
        return ev

    async def _block_stubborn(release: asyncio.Event) -> None:
        task = asyncio.current_task()
        assert task is not None
        r2_tasks.append(task)
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    rel_search = _new_release()
    rel_verify_fanout = _new_release()
    rel_mcp_list = _new_release()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:
            res = await client.post(
                "/api/v1/agent-tokens",
                headers=OWNER,
                json={
                    "name": "budget-probe",
                    "kind": "standard",
                    "grants": [
                        {"notebook": "test", "scopes": ["read"]},
                        {"notebook": "second", "scopes": ["read"]},
                    ],
                },
            )
            assert res.status_code == 201
            secret = res.json()["token"]
            holder = {"Authorization": f"Bearer {secret}"}

            seen_verify_deadlines: list[float | None] = []
            orig_verify_secret_across = grants.verify_secret_across
            orig_verify_one = grants.verify_one

            async def tracked_verify_secret_across(reg, secret_val, *, deadline=None, **kwargs):
                seen_verify_deadlines.append(deadline)
                return await orig_verify_secret_across(reg, secret_val, deadline=deadline, **kwargs)

            async def slow_third_and_second_verify_one(
                reg, slug, secret_val, *, timeout_seconds: float = 3.0
            ):
                if slug == "third":
                    async with asyncio.timeout(min(timeout_seconds, 0.15)):
                        await asyncio.sleep(1.0)
                if slug == "second":
                    verified = await orig_verify_one(
                        reg, slug, secret_val, timeout_seconds=max(3.2, timeout_seconds)
                    )
                    await asyncio.sleep(0.30)
                    return verified
                return await orig_verify_one(
                    reg, slug, secret_val, timeout_seconds=max(3.2, timeout_seconds)
                )

            monkeypatch.setattr(grants, "verify_secret_across", tracked_verify_secret_across)
            monkeypatch.setattr(grants, "verify_one", slow_third_and_second_verify_one)
            monkeypatch.setattr(federated, "REQUEST_BUDGET_SECONDS", search_budget)

            orig_search = Answers.search

            async def slow_search(self, slug: str, req: SearchRequest) -> SearchResult:
                if slug == "second":
                    await _block_stubborn(rel_search)
                    return SearchResult(query=req.query, mode=req.mode, hits=[], timing_ms={})
                return await orig_search(self, slug, req)

            monkeypatch.setattr(Answers, "search", slow_search)

            t0 = time.monotonic()
            r = await client.post(
                "/api/v1/search",
                headers=holder,
                json={"query": "太陽能板電池", "k": 5},
            )
            elapsed = time.monotonic() - t0
            assert r.status_code == 200
            body = r.json()
            assert seen_verify_deadlines and seen_verify_deadlines[0] is not None
            assert elapsed < upper_bound
            assert body["unchecked"] == 1
            assert body["partial"] is True
            statuses = {n["notebook"]: n["status"] for n in body["notebooks"]}
            assert statuses["test"] == "ok"
            assert statuses["second"] == "timeout"
            rel_search.set()
            if r2_tasks:
                await asyncio.wait(r2_tasks, timeout=5.0)

            # Verify whole-request deadline on other verification fan-outs:
            # GET /api/v1/me/notebooks, sign-in without notebook, GET /v1/models, and /mcp.
            monkeypatch.setattr(grants, "verify_secret_across", orig_verify_secret_across)
            monkeypatch.setattr(grants, "REQUEST_DEADLINE_SECONDS", verify_deadline_budget)
            monkeypatch.setattr(mcp_auth, "REQUEST_DEADLINE_SECONDS", verify_deadline_budget)
            orig_check = mcp_auth.check

            async def slow_third_verify_one(reg, slug, secret_val, **kwargs):
                if slug == "third":
                    await _block_stubborn(rel_verify_fanout)
                    return None, True
                return await orig_verify_one(reg, slug, secret_val, **kwargs)

            async def slow_third_check(
                reg, slug, cfg, seconds, secret_val, *scopes: tuple[str, ...]
            ):
                if slug == "third":
                    await _block_stubborn(rel_mcp_list)
                    return (
                        mcp_auth.DatabaseInfo(
                            slug="third", state="unreachable", error="no answer within 3.1 s"
                        ),
                        None,
                    )
                return await orig_check(reg, slug, cfg, max(3.1, seconds), secret_val, *scopes)

            monkeypatch.setattr(grants, "verify_one", slow_third_verify_one)
            monkeypatch.setattr(mcp_auth, "check", slow_third_check)

            r_me = await client.get("/api/v1/me/notebooks", headers=holder)
            assert r_me.status_code == 200
            assert r_me.json()["unchecked"] == 1
            assert [i["slug"] for i in r_me.json()["items"]] == ["second", "test"]
            rel_verify_fanout.set()
            if r2_tasks:
                await asyncio.wait(r2_tasks, timeout=5.0)

            rel_verify_fanout = _new_release()
            r_login = await client.post(
                "/api/v1/session", headers={HEADER: "1"}, json={"token": secret}
            )
            assert r_login.status_code == 200
            assert r_login.json()["notebook"] == "second"
            client.cookies.clear()
            rel_verify_fanout.set()
            if r2_tasks:
                await asyncio.wait(r2_tasks, timeout=5.0)

            rel_verify_fanout = _new_release()
            r_models = await client.get("/v1/models", headers=holder)
            assert r_models.status_code == 200
            assert "1 other notebook(s)" in (r_models.json().get("glm_notice") or "")
            rel_verify_fanout.set()
            if r2_tasks:
                await asyncio.wait(r2_tasks, timeout=5.0)

        # Also verify the global /mcp endpoint shares the whole-request deadline
        # across survey() and search_notebooks.
        async with listening(app) as port:
            async with httpx.AsyncClient(headers=holder, timeout=30) as mcp_http:
                async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp", http_client=mcp_http
                ) as (read_s, write_s, _):
                    async with ClientSession(read_s, write_s) as session:
                        await session.initialize()
                        mcp_list = await session.call_tool("list_notebooks", {})
                        assert not mcp_list.isError
                        assert mcp_list.structuredContent is not None
                        assert mcp_list.structuredContent["unchecked_count"] == 1
                        assert [n["slug"] for n in mcp_list.structuredContent["notebooks"]] == [
                            "second",
                            "test",
                        ]
                        rel_mcp_list.set()
                        if r2_tasks:
                            await asyncio.wait(r2_tasks, timeout=5.0)

                        async def delay_second_check(
                            reg, slug, cfg, seconds, secret_val, *scopes: tuple[str, ...]
                        ):
                            if slug == "third":
                                await asyncio.sleep(0.15)
                                return (
                                    mcp_auth.DatabaseInfo(
                                        slug="third",
                                        state="unreachable",
                                        error="no answer within 0.15 s",
                                    ),
                                    None,
                                )
                            if slug == "second":
                                checked = await orig_check(
                                    reg, slug, cfg, max(3.2, seconds), secret_val, *scopes
                                )
                                await asyncio.sleep(0.30)
                                return checked
                            return await orig_check(
                                reg, slug, cfg, max(3.2, seconds), secret_val, *scopes
                            )

                        rel_search = _new_release()
                        monkeypatch.setattr(mcp_auth, "check", delay_second_check)
                        monkeypatch.setattr(federated, "REQUEST_BUDGET_SECONDS", search_budget)
                        t_mcp = time.monotonic()
                        mcp_sn = await session.call_tool(
                            "search_notebooks", {"query": "太陽能板電池", "k": 5}
                        )
                        mcp_elapsed = time.monotonic() - t_mcp
                        assert not mcp_sn.isError
                        assert mcp_sn.structuredContent is not None
                        assert mcp_elapsed < upper_bound
                        assert mcp_sn.structuredContent["unchecked"] == 1
                        assert mcp_sn.structuredContent["partial"] is True
                        mcp_statuses = {
                            n["notebook"]: n["status"]
                            for n in mcp_sn.structuredContent["notebooks"]
                        }
                        assert mcp_statuses["test"] == "ok"
                        assert mcp_statuses["second"] == "timeout"
                        rel_search.set()
                        if r2_tasks:
                            await asyncio.wait(r2_tasks, timeout=5.0)
    finally:
        for ev in r2_releases:
            ev.set()
        if r2_tasks:
            await asyncio.wait(r2_tasks, timeout=5.0)
            await asyncio.sleep(0.02)
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_r4_execute_federated_search_cleanup_uses_protected(
    three_search_notebooks: tuple[Sandbox, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import time
    from typing import Any

    from glm import asyncio_tools
    from glm.auth import agent_tokens, grants
    from glm.auth.agent_tokens import AgentGrantSpec, AgentTokenCreate
    from glm.retrieve.federated import FederatedSearchRequest, execute_federated_search

    db, models_path, _ = three_search_notebooks
    answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    grace = 0.15
    budget = 3.1
    upper_bound = budget + grace + 5.75
    monkeypatch.setattr(asyncio_tools, "CLEANUP_GRACE_SECONDS", grace, raising=False)

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))

    class _StubbornTaskError(BaseException):
        pass

    release_search = asyncio.Event()
    release_verify = asyncio.Event()
    release_write = asyncio.Event()
    stubborn_tasks: list[asyncio.Task[Any]] = []

    async def _hold_until_released(release: asyncio.Event, msg: str) -> None:
        task = asyncio.current_task()
        assert task is not None
        stubborn_tasks.append(task)
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise _StubbornTaskError(msg)

    try:
        # 1. Search fan-out: child on `second` ignores cancellation past deadline + grace period,
        # then raises an exception. Request returns within deadline + grace, outcome is `timeout`.
        orig_search = Answers.search

        async def stubborn_search(self, slug: str, req: SearchRequest) -> SearchResult:
            if slug == "second":
                await _hold_until_released(release_search, "unretrieved search error after grace")
            return await orig_search(self, slug, req)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Answers, "search", stubborn_search)
            t0 = time.monotonic()
            res = await execute_federated_search(
                answers,
                FederatedSearchRequest(query="太陽能板電池", k=5),
                readable_slugs=["test", "second"],
                deadline=t0 + budget,
            )
            elapsed = time.monotonic() - t0

        assert elapsed < upper_bound
        statuses = {n.notebook: n.status for n in res.notebooks}
        assert statuses == {"second": "timeout", "test": "ok"}
        release_search.set()
        await asyncio.wait(stubborn_tasks, timeout=5.0)
        await asyncio.sleep(0.02)

        # 2. Verification fan-out: stubborn `second` becomes `unchecked`.
        orig_verify_one = grants.verify_one
        minted = tokens.mint("standard")
        async with db.registry.connection("test") as conn, transaction(conn):
            await tokens.insert_grant(
                conn,
                token_id=minted.id,
                token_hash=minted.token_hash,
                kind="standard",
                value=tokens.TokenCreate(name="r4-ver", scopes=["read"]),
            )

        async def stubborn_verify_one(reg, slug, secret_val, **kwargs):
            if slug == "second":
                await _hold_until_released(release_verify, "unretrieved verify error after grace")
            return await orig_verify_one(reg, slug, secret_val, **kwargs)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(grants, "verify_one", stubborn_verify_one)
            t1 = time.monotonic()
            survey = await grants.verify_secret_across(
                db.registry,
                minted.token,
                slugs=["test", "second"],
                timeout_seconds=budget,
                deadline=t1 + budget,
            )
            elapsed_ver = time.monotonic() - t1

        assert elapsed_ver < upper_bound
        assert list(survey.grants) == ["test"]
        assert survey.unchecked == 1
        release_verify.set()
        await asyncio.wait(stubborn_tasks, timeout=5.0)
        await asyncio.sleep(0.02)

        # 3. Owner write fan-out: stubborn `second` gets outcome `unknown`, never `failed`.
        orig_probe = db.registry.probe

        async def stubborn_probe(slug: str, *, force: bool = False, include_counts: bool = False):
            if slug == "second":
                await _hold_until_released(release_write, "unretrieved write error after grace")
            return await orig_probe(slug, force=force, include_counts=include_counts)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(db.registry, "probe", stubborn_probe)
            mp.setattr(agent_tokens, "OWNER_REQUEST_TIMEOUT", budget, raising=False)
            t2 = time.monotonic()
            created = await agent_tokens.create_agent_token(
                db.registry,
                AgentTokenCreate(
                    name="r4-owner",
                    grants=[
                        AgentGrantSpec(notebook="test", scopes=["read"]),
                        AgentGrantSpec(notebook="second", scopes=["read"]),
                    ],
                ),
                "user:owner",
            )
            elapsed_write = time.monotonic() - t2

        assert elapsed_write < upper_bound
        assert created.complete is False
        write_statuses = {item.notebook: item.status for item in created.items}
        assert write_statuses == {"test": "created", "second": "unknown"}

        release_write.set()
        await asyncio.wait(stubborn_tasks, timeout=5.0)
        await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0.05)
        assert loop_exceptions == []
    finally:
        release_search.set()
        release_verify.set()
        release_write.set()
        if stubborn_tasks:
            await asyncio.wait(stubborn_tasks, timeout=5.0)
            await asyncio.sleep(0.02)
            for task in stubborn_tasks:
                if task.done() and not task.cancelled():
                    asyncio_tools._consume_task_exception(task)
        loop.set_exception_handler(orig_handler)


async def test_cancel_during_cleanup() -> None:
    import gc
    import time
    from typing import Any

    from glm.asyncio_tools import _consume_task_exception, cancel_tasks

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))

    started = asyncio.Event()
    finish = asyncio.Event()
    cancellations: list[int] = []
    grace = 0.15

    async def child() -> None:
        started.set()
        while not finish.is_set():
            try:
                await finish.wait()
            except asyncio.CancelledError:
                cancellations.append(1)
        raise RuntimeError("late synthetic failure")

    task: asyncio.Task[None] | None = asyncio.create_task(child())
    try:
        await started.wait()
        before = time.monotonic()
        coordinator = asyncio.create_task(cancel_tasks([task], grace_seconds=grace))
        await asyncio.sleep(0.02)
        coordinator.cancel()
        await asyncio.sleep(0.02)
        coordinator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await coordinator
        elapsed = time.monotonic() - before
        assert elapsed >= grace * 0.8
        assert elapsed < grace + 5.0
        assert not task.done()
        assert len(cancellations) == 1

        finish.set()
        await asyncio.wait([task], timeout=5.0)
        await asyncio.sleep(0.02)
        assert task.done()
        assert not getattr(task, "_log_traceback", False)
        task = None
        gc.collect()
        await asyncio.sleep(0.02)
        assert not [
            ctx
            for ctx in loop_exceptions
            if "Task exception was never retrieved" in ctx.get("message", "")
        ]
        assert loop_exceptions == []
    finally:
        finish.set()
        if task is not None:
            await asyncio.wait([task], timeout=5.0)
            await asyncio.sleep(0.02)
            _consume_task_exception(task)
        loop.set_exception_handler(orig_handler)


def test_r7_notebook_search_status_openapi_schema_and_serialization() -> None:
    from glm.retrieve.federated import NotebookSearchStatus

    schema = NotebookSearchStatus.model_json_schema(mode="serialization")
    props = schema.get("properties") or {}
    assert {"notebook", "status", "hits", "code"} <= set(props)

    ok = NotebookSearchStatus(notebook="nb1", status="ok", hits=4).model_dump()
    assert ok == {"notebook": "nb1", "status": "ok", "hits": 4}
    assert "code" not in ok

    to = NotebookSearchStatus(notebook="nb2", status="timeout", code="search_timeout").model_dump()
    assert to == {"notebook": "nb2", "status": "timeout", "code": "search_timeout"}
    assert "hits" not in to

    unav = NotebookSearchStatus(
        notebook="nb3", status="unavailable", code="notebook_unavailable"
    ).model_dump()
    assert unav == {"notebook": "nb3", "status": "unavailable", "code": "notebook_unavailable"}
    assert "hits" not in unav


async def test_w9_fusion_tie_order_by_local_score(
    three_search_notebooks: tuple[Sandbox, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, models_path, _ = three_search_notebooks
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=models_path)))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            orig_search = Answers.search
            score_map = {"second": 0.016, "test": 0.017, "third": 0.032}

            async def scored_search(self, slug: str, req: SearchRequest) -> SearchResult:
                res = await orig_search(self, slug, req)
                for h in res.hits:
                    h.score = score_map[slug]
                return res

            monkeypatch.setattr(Answers, "search", scored_search)

            r = await client.post(
                "/api/v1/search",
                headers=OWNER,
                json={"query": "太陽能板電池儲能系統", "k": 2},
            )
            assert r.status_code == 200
            items = r.json()["items"]
            assert len(items) == 2
            # Alphabetically last notebook ("third") has the highest local hit.score at rank 1,
            # followed by "test" (0.017), while "second" (0.016) is cut off at k=2.
            assert [item["notebook"] for item in items] == ["third", "test"]
            assert [item["rank"] for item in items] == [1, 2]
            assert [item["local_rank"] for item in items] == [1, 1]
    finally:
        await app.state.token_usage.close()
