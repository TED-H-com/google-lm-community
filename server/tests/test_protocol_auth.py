"""Protocol credentials must clear verification and scope before disclosing readiness."""

import hmac
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from conftest import Sandbox, present
from fastapi import FastAPI
from pydantic import SecretStr
from test_agent_grants import two_notebooks  # noqa: F401
from test_session_limits import session_limit_error

from glm.api.app import create_app
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import SESSION_LIMIT_MESSAGE, Connection, execute, one, transaction
from glm.dto import DatabaseInfo, TokenCreate
from glm.mcp import auth as mcp_auth
from glm.store import archive_fence, tokens

OWNER = "glmi_owner_for_protocol_tests"
UNKNOWN = "x" * 64
NAMED = ("dav", "mcp", "chat", "thread")
ALL = (*NAMED, "global", "models")


@pytest.fixture
async def app(db: Sandbox) -> AsyncIterator[FastAPI]:
    db.registry.settings.auth_disabled = False
    db.registry.settings.owner_token = SecretStr(OWNER)
    app = create_app(registry=db.registry)
    try:
        yield app
    finally:
        await app.state.token_usage.close()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:0"
    ) as http:
        yield http


async def mint(db: Sandbox, *scopes: str) -> str:
    async with db.connection() as conn, transaction(conn):
        return (await tokens.create(conn, TokenCreate(name="protocol", scopes=list(scopes)))).token


async def request(
    client: httpx.AsyncClient, route: str, secret: str, slug: str = "test"
) -> httpx.Response:
    if route == "dav":
        return await client.get(f"/dav/{slug}/info.json", auth=("user", secret))
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    if route == "models":
        return await client.get("/v1/models", headers=headers)
    if route in {"mcp", "global"}:
        return await client.post(
            "/mcp" if route == "global" else f"/mcp/{slug}",
            headers={**headers, "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_notebooks", "arguments": {}},
            },
        )
    return await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": slug,
            "messages": [{"role": "user", "content": "How tall?"}],
            **({"user": "saved-thread"} if route == "thread" else {}),
        },
    )


def check_error(
    response: httpx.Response, route: str, status: int, code: str, retry: str | None = None
) -> None:
    assert response.status_code == status, (route, response.text)
    assert response.headers.get("retry-after") == retry
    if status == 401:
        challenge = 'Basic realm="google-lm Joplin"' if route == "dav" else "Bearer"
        assert response.headers.get("www-authenticate") == challenge
    if route == "dav":
        if status == 401:
            assert response.text == "The notebook address or the Joplin access token is not valid"
        elif status == 403:
            assert response.text == "Access token requires the joplin scope"
        else:
            assert f"({code})" in response.text
    elif route in {"mcp", "global"}:
        assert response.json()["error"] == code
    else:
        assert response.json()["error"]["code"] == code
    if code == "database_unreachable":
        assert SESSION_LIMIT_MESSAGE in response.text
    public = response.text + str(response.headers)
    for marker in ("GLM_SCHEMA_PASSWORD_", "private/path", "ORA-", "DPY-"):
        assert marker not in public


@pytest.mark.parametrize("route", ALL)
async def test_unverified_never_probes(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("unverified credential triggered readiness")

    monkeypatch.setattr(db.registry, "probe", forbidden)
    monkeypatch.setattr(db.registry, "_list_entry", forbidden)
    baseline = await request(client, route, "malformed")
    check_error(baseline, route, 401, "unauthorized")
    rejected = await request(client, route, "glmi_publisher")
    assert rejected.status_code == 403 and rejected.json()["code"] == "insufficient_scope"
    assert "retry-after" not in rejected.headers
    secret = await mint(db, "read", "write", "joplin")
    unknown = await request(client, route, UNKNOWN)
    if route in NAMED:
        missing = await request(client, route, secret, "missing")
        check_error(missing, route, 401, "unauthorized")
        assert missing.content == baseline.content
    await db.registry.close()

    async def full(conn: Connection) -> None:
        raise session_limit_error()

    with monkeypatch.context() as patch:
        patch.setattr(db.registry, "_session_init", full)
        exhausted = await request(client, route, secret)
    assert db.config.password_env
    monkeypatch.delenv(db.config.password_env)
    unconfigured = await request(client, route, secret)
    for response in (unknown, unconfigured, exhausted):
        check_error(response, route, 401, "unauthorized")
        assert response.content == baseline.content


@pytest.mark.parametrize(
    ("route", "scope"),
    [
        ("dav", "read"),
        ("mcp", "joplin"),
        ("chat", "write"),
        ("thread", "read"),
        ("thread", "write"),
    ],
)
async def test_scope_precedes_readiness(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str, scope: str
) -> None:
    calls = []

    async def unavailable(slug: str) -> DatabaseInfo:
        calls.append(slug)
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "probe", unavailable)
    answer = await request(client, route, await mint(db, scope))
    check_error(answer, route, 403, "insufficient_scope")
    assert calls == []


async def was_used(db: Sandbox, slug: str, secret: str) -> bool:
    async with db.registry.connection(slug) as conn:
        token = present(await tokens.verify(conn, secret, record_use=False))
        return token.last_used_at is not None


def mcp_listing(response: httpx.Response) -> dict:
    data = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    return json.loads(data)["result"]["structuredContent"]


@pytest.mark.parametrize("route,scope", [("global", "write"), ("models", "read")])
async def test_global_ready_listing(
    db: Sandbox, client: httpx.AsyncClient, route: str, scope: str
) -> None:
    for credential in (await mint(db, scope), OWNER, ""):
        db.registry.settings.auth_disabled = not credential
        response = await request(client, route, credential)
        assert response.status_code == 200 and "retry-after" not in response.headers
        if route == "global":
            (item,) = mcp_listing(response)["notebooks"]
            assert item["slug"] == db.slug and item["state"] == "ready"
            assert scope in item["scopes"]
        else:
            item = response.json()["data"][0]
            assert item["id"] == db.slug and item["glm_available"] is True


@pytest.mark.parametrize(
    "route,scope", [("global", "joplin"), ("models", "joplin"), ("models", "write")]
)
@pytest.mark.parametrize("state", ["ready", "capacity", "timeout"])
async def test_global_scope_precedes_readiness(
    db: Sandbox,
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    scope: str,
    state: str,
) -> None:
    secret = await mint(db, scope)
    calls = []
    probe = db.registry.probe

    async def observe(slug: str) -> DatabaseInfo:
        calls.append(slug)
        if state == "capacity":
            raise session_limit_error()
        if state == "timeout":
            raise TimeoutError
        return await probe(slug)

    if state == "timeout":
        # With no eligible grants, even an unchecked notebook must not add a notice.
        with db.path.open("a") as file:
            file.write(
                '\n[databases.other]\ndsn="127.0.0.1:1/other"\nuser="X"\npassword_env="GLM_I1_MISSING"\n'
            )
        monkeypatch.delenv("GLM_I1_MISSING", raising=False)
    monkeypatch.setattr(db.registry, "probe", observe)
    response = await request(client, route, secret)
    await app.state.token_usage.drain()
    assert not await was_used(db, db.slug, secret)
    assert db.slug not in mcp_auth._silent.get(db.registry, {})
    if route == "global":
        check_error(response, route, 403, "insufficient_scope")
    else:
        assert response.status_code == 200 and "retry-after" not in response.headers
        assert response.json() == {"object": "list", "data": []}
    assert calls == []


@pytest.mark.usefixtures("two_notebooks")
@pytest.mark.parametrize("route", ["global", "models"])
@pytest.mark.parametrize("capacity", [False, True])
async def test_global_mixed_scopes(
    db: Sandbox,
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    capacity: bool,
) -> None:
    shared = tokens.mint()
    for slug, scope in ((db.slug, "read"), ("second", "joplin")):
        async with db.registry.connection(slug) as conn, transaction(conn):
            await tokens.insert_grant(
                conn,
                token_id=shared.id,
                token_hash=shared.token_hash,
                kind=shared.kind,
                value=TokenCreate(name="shared", scopes=[scope]),
            )
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update schema_migrations set checksum='pending' where version=1")
    db.registry.invalidate(db.slug)
    calls = []
    probe = db.registry.probe

    async def observe(slug: str) -> DatabaseInfo:
        calls.append(slug)
        if slug == "second" and capacity:
            raise session_limit_error()
        return await probe(slug)

    monkeypatch.setattr(db.registry, "probe", observe)
    response = await request(client, route, shared.token)
    await app.state.token_usage.drain()
    assert response.status_code == 200 and "retry-after" not in response.headers
    assert not await was_used(db, "second", shared.token)
    assert await was_used(db, db.slug, shared.token)
    assert calls == [db.slug]
    if route == "global":
        result = mcp_listing(response)
        assert result["unchecked"] is None and result["unchecked_count"] == 0
        (notebook,) = result["notebooks"]
        assert notebook["slug"] == db.slug and notebook["state"] == "needs_migration"
    else:
        assert "glm_notice" not in response.json()
        (model,) = response.json()["data"]
        assert model["id"] == db.slug and model["glm_state"] == "needs_migration"
        assert model["glm_available"] is False


@pytest.mark.parametrize("route", NAMED)
async def test_scoped_and_owner_availability(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    secret = await mint(db, "read", "write", "joplin")
    real_probe = db.registry.probe
    async with db.connection() as conn:
        old = present(await one(conn, "select checksum from schema_migrations where version=1"))

    async def fail(slug: str) -> DatabaseInfo:
        if state == "capacity":
            raise OSError("private/path") from session_limit_error()
        if state == "configuration":
            raise MissingNotebookConfiguration("private/path")
        if state == "transient":
            raise OSError("private/path")
        return await real_probe(slug)

    async def no_lookup(*args, **kwargs):
        pytest.fail("owner authentication attempted a notebook token lookup")

    monkeypatch.setattr(db.registry, "probe", fail)
    if route != "dav":
        with monkeypatch.context() as patch:
            patch.setattr(tokens, "verify", no_lookup)
            check_error(
                await request(client, route, OWNER, "absent"), route, 404, "notebook_not_found"
            )
    for state, code, retry in (
        ("capacity", "database_unreachable", "30"),
        ("configuration", "notebook_configuration_unavailable", None),
        ("transient", "notebook_unreachable", "30"),
        ("migration", "notebook_needs_migration", None),
        ("closed", "notebook_needs_migration", None),
    ):
        if state in {"migration", "closed"}:
            async with db.connection() as conn, transaction(conn):
                if state == "migration":
                    await execute(
                        conn, "update schema_migrations set checksum='pending' where version=1"
                    )
                else:
                    await execute(
                        conn, "update schema_migrations set checksum=:checksum where version=1", old
                    )
                    await archive_fence.close(conn)
            db.registry.invalidate(db.slug)
        check_error(await request(client, route, secret), route, 503, code, retry)
        if route != "dav":
            with monkeypatch.context() as patch:
                patch.setattr(tokens, "verify", no_lookup)
                check_error(await request(client, route, OWNER), route, 503, code, retry)


async def test_dav_owner_comparison_and_retirement(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    compare, verify = hmac.compare_digest, tokens.verify

    def observe(left, right):
        if left == right == password.encode():
            calls.append("compare")
        return compare(left, right)

    async def lookup(conn, plaintext, **kwargs):
        calls.append("verify")
        return await verify(conn, plaintext, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(hmac, "compare_digest", observe)
        patch.setattr(tokens, "verify", lookup)
        for password in (OWNER, "非英文密碼", UNKNOWN):
            db.registry.settings.owner_token = SecretStr(password)
            calls.clear()
            check_error(await request(client, "dav", password), "dav", 401, "unauthorized")
            assert calls[0] == "compare" and "verify" in calls

    secret = await mint(db, "joplin")
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update joplin_state set enabled=1, generation='current'")
    retired = "test/@retired"
    check_error(await request(client, "dav", UNKNOWN, retired), "dav", 401, "unauthorized")
    check_error(
        await request(client, "dav", await mint(db, "read"), retired),
        "dav",
        403,
        "insufficient_scope",
    )
    check_error(await request(client, "dav", secret, retired), "dav", 503, "target_unavailable")


@pytest.mark.parametrize("route", ["global", "models"])
async def test_mixed_survey_keeps_unchecked_anonymous(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    secret = await mint(db, "read")
    with db.path.open("a") as file:
        for name in ("saturated", "misconfigured"):
            file.write(
                f'\n[databases.{name}]\ndsn="127.0.0.1:1/{name}"\nuser="X"\npassword_env="GLM_I1_MISSING"\n'
            )
    monkeypatch.delenv("GLM_I1_MISSING", raising=False)
    pool = db.registry.pool

    async def limited(slug: str):
        if slug == "saturated":
            raise session_limit_error()
        return await pool(slug)

    monkeypatch.setattr(db.registry, "pool", limited)
    for closed in (False, True):
        if closed:
            async with db.connection() as conn, transaction(conn):
                await archive_fence.close(conn)
            db.registry.invalidate(db.slug)
        response = await request(client, route, secret)
        assert response.status_code == 200 and "retry-after" not in response.headers
        for marker in (
            "saturated",
            "misconfigured",
            "GLM_I1_MISSING",
            "ORA-",
            "configuration_unavailable",
        ):
            assert marker not in response.text
        if route == "models":
            assert "2 other notebook(s)" in response.json()["glm_notice"]
            item = response.json()["data"][0]
            assert item["id"] == "test" and item["glm_available"] == (not closed)
        else:
            result = mcp_listing(response)
            assert result["unchecked_count"] == 2
            assert result["notebooks"][0]["slug"] == "test"
        if closed:
            assert "needs_migration" in response.text
    check_error(await request(client, route, UNKNOWN), route, 401, "unauthorized")


async def test_dav_has_no_owner_bypass(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    async def probe(slug: str) -> DatabaseInfo:
        calls.append(slug)
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "probe", probe)
    bearer = await client.get("/dav/test/", headers={"Authorization": f"Bearer {OWNER}"})
    check_error(bearer, "dav", 401, "unauthorized")
    db.registry.settings.auth_disabled = True
    check_error(await request(client, "dav", UNKNOWN), "dav", 401, "unauthorized")
    assert calls == []


@pytest.mark.parametrize("route", ["global", "models"])
async def test_global_authenticated_capacity(
    db: Sandbox, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    async def full(slug: str) -> DatabaseInfo:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "probe", full)
    for credential in (await mint(db, "read"), OWNER):
        check_error(
            await request(client, route, credential), route, 503, "database_unreachable", "30"
        )


async def test_dav_unready_records_scoped_usage(db: Sandbox) -> None:
    db.registry.settings.auth_disabled = False
    secret = await mint(db, "joplin")
    async with db.connection() as conn, transaction(conn):
        await execute(conn, "update schema_migrations set checksum='pending' where version=1")
    db.registry.invalidate(db.slug)
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            check_error(await request(http, "dav", secret), "dav", 503, "notebook_needs_migration")
        await app.state.token_usage.drain()
        async with db.connection() as conn:
            token = present(await tokens.verify(conn, secret, record_use=False))
            assert token.last_used_at is not None
    finally:
        await app.state.token_usage.close()
