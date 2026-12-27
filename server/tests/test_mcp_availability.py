"""Global endpoints with one notebook that never answers (a blackholed address)."""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox, admin_args
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp_support import drop_own_schema
from pydantic import SecretStr
from test_answer_disconnect import listening

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import execute, transaction
from glm.dto import DatabaseInfo, TokenCreate
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.store import tokens

type Blackhole = tuple[str, Callable[[], Awaitable[None]]]


@pytest.fixture
async def blackhole() -> AsyncIterator[Blackhole]:
    """A private stalled handshake, independent of host routing and other workers."""
    writers: list[asyncio.StreamWriter] = []

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)

    async def close() -> None:
        server.close()
        for writer in writers:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in writers))
        await server.wait_closed()

    try:
        yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}/FREEPDB1", close
    finally:
        await close()


@pytest.fixture
async def three(db: Sandbox, tmp_path: Path, monkeypatch, blackhole: Blackhole):
    silent_dsn, close_peer = blackhole
    path = tmp_path / "models.toml"
    path.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\nfast="fake"\n')
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))
    db.registry.settings.owner_token = SecretStr("three-owner")
    username = "GLMT_" + secrets.token_hex(12).upper()
    password_env = "GLM_MCP_SECOND_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(password_env, secrets.token_urlsafe(32))
    monkeypatch.setenv("GLM_MCP_BLACKHOLE_PASSWORD", "unused")
    config = DatabaseConfig(dsn=admin_args()["dsn"], user=username, password_env=password_env)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])
    original = db.path.read_text()
    try:
        db.path.write_text(
            original
            + f'\n[databases.second]\ndsn="{config.dsn}"\nuser="{username}"\n'
            + f'password_env="{password_env}"\n'
            + f'\n[databases.silent]\ndsn="{silent_dsn}"\nuser="GLM_SILENT"\n'
            + 'password_env="GLM_MCP_BLACKHOLE_PASSWORD"\n'
        )
        await initialize(db.registry, "second", "Second notebook", "fake")
        async with db.connection() as conn, transaction(conn):
            reader = await tokens.create(conn, TokenCreate(name="reader", scopes=["read"]))
        app = create_app(registry=db.registry)
        app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=path)))
        async with listening(app) as port:
            yield db, f"http://127.0.0.1:{port}", reader.token
    finally:
        # End the deliberately stalled handshakes before joining pool cleanup.
        await close_peer()
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()  # entries() schedules closure; close() joins it.
        await drop_own_schema(username)


async def mcp_listing(url: str, token: str) -> tuple[float, list[str], str]:
    started = time.perf_counter()
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=200) as http:
        async with streamable_http_client(url + "/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = [t.name for t in (await session.list_tools()).tools]
                elapsed = time.perf_counter() - started
                listing = await session.call_tool("list_notebooks", {})
                text = "".join(c.text for c in listing.content if isinstance(c, types.TextContent))
    return elapsed, names, text


async def test_global_endpoints_with_a_silent_notebook(three):
    db, url, reader = three
    from glm.mcp import auth

    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer three-owner"}, timeout=200
    ) as client:
        started = time.perf_counter()
        cold = await client.get("/v1/models")
        seconds = time.perf_counter() - started
        print(f"THREE GET /v1/models (owner, first request): {seconds:.2f} s", flush=True)
        assert cold.status_code == 200 and seconds < 6
    auth._silent.clear()  # The MCP measurement below starts cold as well.
    for label, token in (("owner", "three-owner"), ("notebook token", reader)):
        elapsed, names, listing = await mcp_listing(url, token)
        print(f"THREE /mcp initialize+tools/list ({label}): {elapsed:.2f} s, {len(names)} tools")
        print("THREE list_notebooks:", listing.replace("\n", " ")[:600])
        # Parallel checks, each within GLM_MCP_PROBE_SECONDS (3 s): never the 30 s connect.
        assert elapsed < 12, elapsed
        assert "search" in names
        if label == "owner":
            assert "- test: ready" in listing and "- second: ready" in listing
            assert "- silent: unreachable" in listing and "glm db check silent" in listing
        else:
            assert "- test: ready" in listing and "silent" not in listing
            assert "did not answer" in listing
        async with httpx.AsyncClient(
            base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=200
        ) as client:
            started = time.perf_counter()
            models = await client.get("/v1/models")
            seconds = time.perf_counter() - started
            print(
                f"THREE GET /v1/models ({label}): {seconds:.2f} s,",
                models.status_code,
                models.text[:600],
                flush=True,
            )
            assert models.status_code == 200 and seconds < 6
            ids = {m["id"]: m for m in models.json()["data"]}
            assert ids["test"]["glm_available"] is True
            if label == "owner":
                assert ids["silent"]["glm_available"] is False
                assert ids["silent"]["glm_state"] == "unreachable"
                named = await client.post(
                    "/v1/chat/completions",
                    json={"model": "silent", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert named.status_code == 503 and named.headers["retry-after"]
                assert "not reachable" in named.json()["error"]["message"]


async def test_a_notebook_that_needs_migration_says_so(three):
    db, url, reader = three
    async with db.registry.connection("second") as conn, transaction(conn):
        await execute(
            conn,
            "delete from schema_migrations where version=(select max(version) "
            "from schema_migrations)",
        )
    db.registry.invalidate("second")
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": "Bearer three-owner"}, timeout=60
    ) as client:
        models = (await client.get("/v1/models")).json()["data"]
        second = next(m for m in models if m["id"] == "second")
        assert second["glm_available"] is False and second["glm_state"] == "needs_migration"
        assert "glm db migrate second" in second["glm_reason"]
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "second", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 503, response.text
        error = response.json()["error"]
        assert error["code"] == "notebook_needs_migration"
        assert error["message"] == (
            "Notebook `second` needs a database migration: run `glm db migrate second`."
        )
        mcp = await client.post("/mcp/second", json={})
        assert mcp.status_code == 503 and "glm db migrate second" in mcp.text
    _, _, listing = await mcp_listing(url, "three-owner")
    assert "- second: needs_migration. Notebook `second` needs a database migration" in listing


async def test_verified_token_receives_readiness_error_with_scope_and_retry_after(
    three, monkeypatch
):
    db, url, reader = three
    async with db.registry.connection("second") as conn, transaction(conn):
        second_reader = (
            await tokens.create(conn, TokenCreate(name="second-reader", scopes=["read"]))
        ).token
        second_writer = (
            await tokens.create(conn, TokenCreate(name="second-writer", scopes=["write"]))
        ).token
        await execute(
            conn,
            "delete from schema_migrations where version=(select max(version) "
            "from schema_migrations)",
        )
    db.registry.invalidate("second")

    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {second_reader}"}, timeout=60
    ) as client:
        models = (await client.get("/v1/models")).json()["data"]
        second = next(m for m in models if m["id"] == "second")
        assert second["glm_available"] is False and second["glm_state"] == "needs_migration"
        assert "glm db migrate second" in second["glm_reason"]

        response = await client.post(
            "/v1/chat/completions",
            json={"model": "second", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 503, response.text
        assert "retry-after" not in response.headers
        error = response.json()["error"]
        assert error["code"] == "notebook_needs_migration"
        assert error["message"] == (
            "Notebook `second` needs a database migration: run `glm db migrate second`."
        )

        mcp = await client.post("/mcp/second", json={})
        assert mcp.status_code == 503, mcp.text
        assert "retry-after" not in mcp.headers
        assert mcp.json() == {
            "error": "notebook_needs_migration",
            "detail": "Notebook `second` needs a database migration: run `glm db migrate second`.",
        }

        need_write = await client.post(
            "/v1/chat/completions",
            json={
                "model": "second",
                "user": "persisted-thread",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert need_write.status_code == 403, need_write.text
        assert need_write.json()["error"]["code"] == "insufficient_scope"

        silent_chat = await client.post(
            "/v1/chat/completions",
            json={"model": "silent", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert silent_chat.status_code == 401
        silent_mcp = await client.post("/mcp/silent", json={})
        assert silent_mcp.status_code == 401

    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {second_writer}"}, timeout=60
    ) as client:
        mcp = await client.post("/mcp/second", json={})
        assert mcp.status_code == 503
        assert mcp.json()["error"] == "notebook_needs_migration"
        no_read = await client.post(
            "/v1/chat/completions",
            json={"model": "second", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert no_read.status_code == 403, no_read.text
        assert no_read.json()["error"]["code"] == "insufficient_scope"

    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {reader}"}, timeout=60
    ) as client:
        unverified_chat = await client.post(
            "/v1/chat/completions",
            json={"model": "second", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert unverified_chat.status_code == 401
        unverified_mcp = await client.post("/mcp/second", json={})
        assert unverified_mcp.status_code == 401

    real_probe = db.registry.probe

    async def unreachable_second(slug: str, **kwargs):
        if slug == "second":
            return DatabaseInfo(slug="second", state="unreachable", error="ora-down")
        return await real_probe(slug, **kwargs)

    monkeypatch.setattr(db.registry, "probe", unreachable_second)
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {second_reader}"}, timeout=60
    ) as client:
        transient_chat = await client.post(
            "/v1/chat/completions",
            json={"model": "second", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert transient_chat.status_code == 503, transient_chat.text
        assert transient_chat.headers.get("retry-after") == "30"
        assert transient_chat.json()["error"]["code"] == "notebook_unreachable"
        assert "ora-down" not in transient_chat.text

        transient_mcp = await client.post("/mcp/second", json={})
        assert transient_mcp.status_code == 503, transient_mcp.text
        assert transient_mcp.headers.get("retry-after") == "30"
        assert transient_mcp.json()["error"] == "notebook_unreachable"
        assert "ora-down" not in transient_mcp.text
