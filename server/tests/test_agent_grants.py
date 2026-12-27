"""Real-Oracle tests for shared credential store primitives, grant verifier and usage map."""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import oracledb
import pytest
from conftest import Sandbox, admin_args, present
from mcp_support import drop_own_schema
from pydantic import SecretStr

from glm.answer.service import Answers
from glm.api.app import create_app
from glm.auth import agent_tokens, grants
from glm.db.lifecycle import bootstrap, initialize
from glm.db.registry import DatabaseConfig
from glm.db.sql import execute, one, transaction
from glm.dto import TokenCreate, now
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.mcp import auth as mcp_auth
from glm.retrieve import federated
from glm.store import tokens


@pytest.fixture
async def two_notebooks(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Sandbox]:
    db.registry.settings.owner_token = SecretStr("owner-secret")
    db.registry.settings.auth_disabled = False
    username = "GLMT_" + secrets.token_hex(12).upper()
    password_env = "GLM_SECOND_PW_" + secrets.token_hex(6).upper()
    monkeypatch.setenv(password_env, secrets.token_urlsafe(32))
    config = DatabaseConfig(dsn=admin_args()["dsn"], user=username, password_env=password_env)
    await bootstrap(config, admin_args()["user"], admin_args()["password"])
    original = db.path.read_text()
    try:
        db.path.write_text(
            original
            + f'\n[databases.second]\ndsn = "{config.dsn}"\nuser = "{username}"\n'
            + f'password_env = "{password_env}"\nquota_gb = 20\n'
        )
        await initialize(db.registry, "second", "第二筆記本", "fake")
        yield db
    finally:
        db.path.write_text(original)
        await db.registry.entries()
        await db.registry.close()
        await drop_own_schema(username)


async def test_partial_creation_preserves_secret_on_session_limit(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from typer.testing import CliRunner

    from glm.cli.common import SESSION_LIMIT_MESSAGE
    from glm.cli.main import app as cli
    from glm.db.registry import DatabaseInfo, DatabaseRegistry

    db = two_notebooks
    original_probe = DatabaseRegistry.probe

    async def refuse_one(self, slug, *args, **kwargs):
        if slug == "second":
            return DatabaseInfo(slug=slug, state="unreachable", error="DatabaseError, ORA-00018")
        return await original_probe(self, slug, *args, **kwargs)

    monkeypatch.setattr(DatabaseRegistry, "probe", refuse_one)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/agent-tokens",
            headers={"Authorization": "Bearer owner-secret"},
            json={
                "name": "partial",
                "grants": [
                    {"notebook": "test", "scopes": ["read"]},
                    {"notebook": "second", "scopes": ["read"]},
                ],
            },
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    result = response.json()
    assert [item["status"] for item in result["items"]] == ["created", "failed"]
    async with db.connection() as conn:
        assert await tokens.verify(conn, result["token"], record_use=False) is not None

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    command = await asyncio.to_thread(
        CliRunner().invoke,
        cli,
        ["agent-token", "create", "--notebook", "test", "--notebook", "second"],
    )
    assert command.exit_code != 0
    lines = command.output.splitlines()
    assert len(lines) == 1
    message, separator, partial = lines[0].partition("; partial result: ")
    assert SESSION_LIMIT_MESSAGE in message
    assert separator
    cli_result = json.loads(partial)
    assert [item["status"] for item in cli_result["items"]] == ["created", "failed"]
    async with db.connection() as conn:
        assert await tokens.verify(conn, cli_result["token"], record_use=False) is not None


async def test_partial_search_keeps_healthy_notebook_on_session_limit(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db.registry import DatabaseInfo, DatabaseRegistry

    db = two_notebooks
    original_probe = DatabaseRegistry.probe

    async def refuse_one(self, slug, *args, **kwargs):
        if slug == "second":
            return DatabaseInfo(slug=slug, state="unreachable", error="DatabaseError, ORA-00018")
        return await original_probe(self, slug, *args, **kwargs)

    monkeypatch.setattr(DatabaseRegistry, "probe", refuse_one)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/search",
            headers={"Authorization": "Bearer owner-secret"},
            json={"query": "unmatched", "mode": "text"},
        )
    assert response.status_code == 200
    result = response.json()
    assert result["partial"] is True
    assert [(item["notebook"], item["status"]) for item in result["notebooks"]] == [
        ("second", "unavailable"),
        ("test", "ok"),
    ]


async def test_store_mint_insert_copy_list_and_revoke_primitives(two_notebooks: Sandbox) -> None:
    db = two_notebooks
    minted = tokens.mint("standard")
    assert len(minted.token) == 64 and not minted.token.startswith("glmi_")

    exp_a = now() + timedelta(days=1)
    exp_b = now() + timedelta(days=2)
    async with db.registry.connection("test") as conn, transaction(conn):
        status_a, rec_a = await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="agent-a", scopes=["read"], expires_at=exp_a),
        )
        assert status_a == "created"
        assert rec_a.id == minted.id and rec_a.scopes == ["read"]
        assert tokens.kind_of(rec_a) == "standard"

    # Read material from source without plaintext, then copy to second with distinct local fields.
    async with db.registry.connection("test") as conn:
        material = await tokens.read_source_for_copy(conn, minted.id)
    assert material.token_hash == minted.token_hash and material.kind == "standard"

    async with db.registry.connection("second") as conn, transaction(conn):
        status_b, rec_b = await tokens.insert_grant(
            conn,
            token_id=material.record.id,
            token_hash=material.token_hash,
            kind=material.kind,
            value=TokenCreate(name="agent-b", scopes=["write", "joplin"], expires_at=exp_b),
            check_existing=True,
        )
        assert status_b == "created"
        assert rec_b.id == minted.id and rec_b.scopes == ["write", "joplin"]

        # Exact replay returns unchanged.
        replay_status, replay_rec = await tokens.insert_grant(
            conn,
            token_id=material.record.id,
            token_hash=material.token_hash,
            kind=material.kind,
            value=TokenCreate(name="agent-b", scopes=["write", "joplin"], expires_at=exp_b),
            check_existing=True,
        )
        assert replay_status == "unchanged" and replay_rec.id == minted.id

        # Differing scopes/name/expiry/hash conflicts.
        with pytest.raises(tokens.GrantConflictError):
            await tokens.insert_grant(
                conn,
                token_id=material.record.id,
                token_hash=material.token_hash,
                kind=material.kind,
                value=TokenCreate(name="agent-b", scopes=["read"], expires_at=exp_b),
                check_existing=True,
            )

    # Publisher mint and copy resolve independent local producer IDs.
    pub_mint = tokens.mint("publisher")
    assert pub_mint.token.startswith("glmi_") and len(pub_mint.token) == 69
    async with db.registry.connection("test") as conn, transaction(conn):
        # Create dummy producer in test first so test and second have different ULIDs for curator.
        await tokens.create(conn, TokenCreate(name="other", scopes=["ingest"], producer="other"))
        _, pub_a = await tokens.insert_grant(
            conn,
            token_id=pub_mint.id,
            token_hash=pub_mint.token_hash,
            kind="publisher",
            value=TokenCreate(name="pub", scopes=["ingest"], producer="curator"),
        )
    async with db.registry.connection("second") as conn, transaction(conn):
        _, pub_b = await tokens.insert_grant(
            conn,
            token_id=pub_mint.id,
            token_hash=pub_mint.token_hash,
            kind="publisher",
            value=TokenCreate(name="pub", scopes=["ingest"], producer="curator"),
            check_existing=True,
        )
    assert pub_a.producer == "curator" and pub_b.producer == "curator"
    assert pub_a.producer_id != pub_b.producer_id

    # Revoking in test leaves second active; revoked source cannot be copied.
    async with db.registry.connection("test") as conn, transaction(conn):
        revoked = await tokens.revoke_if_present(conn, minted.id)
        assert revoked is not None and revoked.revoked_at is not None
        assert await tokens.revoke_if_present(conn, "01K00000000000000000000000") is None
        with pytest.raises(tokens.TokenInactiveError):
            await tokens.read_source_for_copy(conn, minted.id)
        with pytest.raises(tokens.GrantConflictError):
            await tokens.insert_grant(
                conn,
                token_id=minted.id,
                token_hash=minted.token_hash,
                kind="standard",
                value=TokenCreate(name="agent-a", scopes=["read"], expires_at=exp_a),
                check_existing=True,
            )


async def test_slow_aliases_do_not_starve_a_healthy_database(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = two_notebooks
    minted = tokens.mint("standard")
    async with db.registry.connection("test") as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="healthy", scopes=["read"]),
        )
    config = (await db.registry.entries())["second"]
    with db.path.open("a") as file:
        for index in range(8):
            file.write(
                f'\n[databases.a{index}]\ndsn = "{config.dsn}"\nuser = "{config.user}"\n'
                f'password_env = "{config.password_env}"\n'
            )
    original = grants.verify_one
    calls: list[str] = []

    async def slow(reg, slug, secret, *, timeout_seconds=3.0):
        calls.append(slug)
        if slug.startswith("a") or slug == "second":
            await asyncio.sleep(10)
        return await original(reg, slug, secret, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(grants, "verify_one", slow)
    survey = await grants.verify_secret_across(
        db.registry, minted.token, concurrency=2, deadline=time.monotonic() + 1.5
    )
    assert "test" in survey.grants
    assert sum(slug.startswith("a") or slug == "second" for slug in calls) == 1


@pytest.mark.parametrize("identity", ["owner", "token"])
async def test_protocol_slow_aliases_do_not_starve_healthy_notebook(
    two_notebooks: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    db = two_notebooks
    minted = tokens.mint("standard")
    async with db.connection() as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="reader", scopes=["read"]),
        )
    config = (await db.registry.entries())["second"]
    with db.path.open("a") as file:
        for index in range(6):
            file.write(
                f'\n[databases.a{index}]\ndsn = "{config.dsn}"\nuser = "{config.user}"\n'
                f'password_env = "{config.password_env}"\n'
            )
    model_file = tmp_path / "models.toml"
    model_file.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\n')
    monkeypatch.setenv("GLM_MODELS_FILE", str(model_file))
    check = mcp_auth.check

    async def slow_check(reg, slug, cfg, seconds, secret, *scopes: tuple[str, ...]):
        if slug != "test":
            await asyncio.sleep(10)
        return await check(reg, slug, cfg, seconds, secret, *scopes)

    monkeypatch.setattr(mcp_auth, "check", slow_check)
    monkeypatch.setattr(mcp_auth, "REQUEST_DEADLINE_SECONDS", 2.0)
    app = create_app(registry=db.registry)
    owner = db.registry.settings.owner_token
    assert owner is not None
    credential = owner.get_secret_value() if identity == "owner" else minted.token
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/models", headers={"Authorization": f"Bearer {credential}"})
    await app.state.token_usage.drain()
    assert response.status_code == 200
    models = {item["id"]: item for item in response.json()["data"]}
    assert models["test"]["glm_available"] is True


async def test_federated_search_slow_aliases_do_not_starve_healthy_notebook(
    two_notebooks: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = two_notebooks
    config = (await db.registry.entries())["second"]
    with db.path.open("a") as file:
        for index in range(6):
            file.write(
                f'\n[databases.a{index}]\ndsn = "{config.dsn}"\nuser = "{config.user}"\n'
                f'password_env = "{config.password_env}"\n'
            )
    model_file = tmp_path / "models.toml"
    model_file.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\n')
    monkeypatch.setenv("GLM_MODELS_FILE", str(model_file))
    probe = db.registry.probe

    async def slow_probe(slug, **kwargs):
        if slug != "test":
            await asyncio.sleep(10)
        return await probe(slug, **kwargs)

    monkeypatch.setattr(db.registry, "probe", slow_probe)
    monkeypatch.setattr(federated, "REQUEST_BUDGET_SECONDS", 2.0)
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry, Profiles(ModelSettings(models_file=model_file)))
    owner = db.registry.settings.owner_token
    assert owner is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/search",
            headers={"Authorization": f"Bearer {owner.get_secret_value()}"},
            json={"query": "energy", "mode": "text"},
        )
    assert response.status_code == 200
    statuses = {item["notebook"]: item for item in response.json()["notebooks"]}
    assert statuses["test"]["status"] == "ok"


async def test_aliases_share_one_verification_result(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    minted = tokens.mint("standard")
    async with db.connection() as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="reader", scopes=["read"]),
        )
    db.path.write_text(
        db.path.read_text() + db.path.read_text().replace("[databases.test]", "[databases.alias]")
    )
    calls: list[str] = []
    original = grants.verify_one

    async def counted(reg, slug, secret, *, timeout_seconds=3.0):
        calls.append(slug)
        return await original(reg, slug, secret, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(grants, "verify_one", counted)
    survey = await grants.verify_secret_across(db.registry, minted.token, require_ready=True)
    assert set(survey.grants) == {"alias", "test"}
    assert survey.unchecked == 0
    assert calls == ["alias"]


async def test_verification_falls_back_from_broken_first_alias(db: Sandbox, tmp_path: Path) -> None:
    minted = tokens.mint("standard")
    async with db.connection() as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="reader", scopes=["read"]),
        )
    await db.registry.close()
    assert db.config.password_env is not None
    original = db.path.read_text()
    broken = original.replace("[databases.test]", "[databases.aa_broken]").replace(
        f'password_env = "{db.config.password_env}"',
        f'password_file = "{tmp_path / "missing-password"}"',
    )
    db.path.write_text(broken + original)
    survey = await grants.verify_secret_across(db.registry, minted.token)
    assert "test" in survey.grants
    assert survey.grants["test"].token is not None


async def test_broken_alias_is_not_offered_as_a_verified_session(
    db: Sandbox, tmp_path: Path
) -> None:
    minted = tokens.mint("standard")
    async with db.connection() as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="reader", scopes=["read"]),
        )
    await db.registry.close()
    assert db.config.password_env is not None
    original = db.path.read_text()
    broken = original.replace("[databases.test]", "[databases.aa_broken]").replace(
        f'password_env = "{db.config.password_env}"',
        f'password_file = "{tmp_path / "missing-password"}"',
    )
    db.path.write_text(broken + original)
    survey = await grants.verify_secret_across(db.registry, minted.token, require_ready=True)
    assert set(survey.grants) == {"test"}
    assert survey.unchecked == 1

    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        response = await client.post("/api/v1/session", json={"token": minted.token})
        assert response.status_code == 200
        assert response.json()["notebook"] == "test"
        assert (await client.get("/api/v1/session")).json()["authenticated"] is True


@pytest.mark.parametrize("operation", ["create", "list", "revoke"])
async def test_slow_aliases_do_not_starve_owner_grant_operations(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    db = two_notebooks
    minted = tokens.mint("standard")
    async with db.registry.connection("test") as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="healthy", scopes=["read"]),
        )
    config = (await db.registry.entries())["second"]
    with db.path.open("a") as file:
        for index in range(5):
            file.write(
                f'\n[databases.a{index}]\ndsn = "{config.dsn}"\nuser = "{config.user}"\n'
                f'password_env = "{config.password_env}"\n'
            )
    original = db.registry.probe

    async def slow_probe(slug, **kwargs):
        if slug.startswith("a") or slug == "second":
            await asyncio.sleep(10)
        return await original(slug, **kwargs)

    monkeypatch.setattr(db.registry, "probe", slow_probe)
    monkeypatch.setattr(agent_tokens, "OWNER_CONCURRENCY", 2)
    monkeypatch.setattr(agent_tokens, "OWNER_REQUEST_TIMEOUT", 1.5)
    monkeypatch.setattr(agent_tokens, "OWNER_OPERATION_TIMEOUT", 10)
    if operation == "create":
        value = agent_tokens.AgentTokenCreate(
            name="other",
            grants=[
                agent_tokens.AgentGrantSpec(notebook=slug, scopes=["read"])
                for slug in [*(f"a{index}" for index in range(5)), "test"]
            ],
        )
        result = await agent_tokens.create_agent_token(db.registry, value, "owner")
        assert next(item for item in result.items if item.notebook == "test").status == "created"
    elif operation == "list":
        result = await agent_tokens.list_agent_grants(db.registry, minted.id)
        assert any(item.notebook == "test" for item in result.items)
    else:
        result = await agent_tokens.revoke_agent_grants_all(db.registry, minted.id, "owner")
        assert next(item for item in result.items if item.notebook == "test").status == "revoked"


async def test_shared_verifier_statement_count_revocation_and_multi_grant_usage(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = two_notebooks
    minted = tokens.mint("standard")
    for slug in ("test", "second"):
        async with db.registry.connection(slug) as conn, transaction(conn):
            await tokens.insert_grant(
                conn,
                token_id=minted.id,
                token_hash=minted.token_hash,
                kind="standard",
                value=TokenCreate(name=f"reader-{slug}", scopes=["read"]),
            )
        await db.registry.probe(slug)

    # Measure verification SQL statements across warm connections: exactly 1 SELECT per notebook.
    original = oracledb.AsyncCursor.execute
    calls: list[str] = []

    async def counted(cursor, statement, *args, **kwargs):
        calls.append(" ".join(statement.split()))
        return await original(cursor, statement, *args, **kwargs)

    monkeypatch.setattr(oracledb.AsyncCursor, "execute", counted)
    survey = await grants.verify_secret_across(db.registry, minted.token)
    monkeypatch.setattr(oracledb.AsyncCursor, "execute", original)
    assert sorted(survey.grants) == ["second", "test"]
    assert survey.unchecked == 0
    assert len(calls) == 2

    # Multi-grant usage map touches last_used_at in EVERY used notebook, not just the last one.
    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {minted.token}"}
            )
            assert resp.status_code == 200
        await app.state.token_usage.drain()
        for slug in ("test", "second"):
            async with db.registry.connection(slug) as conn:
                row = present(
                    await one(
                        conn,
                        "select last_used_at from access_tokens where id=:id",
                        {"id": minted.id},
                    )
                )
                assert row["last_used_at"] is not None, slug

        # Revocation in test takes effect on the very next request; second remains verified.
        async with db.registry.connection("test") as conn, transaction(conn):
            await tokens.revoke(conn, minted.id)
        next_survey = await grants.verify_secret_across(db.registry, minted.token)
        assert list(next_survey.grants) == ["second"]

        # Readiness failure after verification keeps the verified grant in unavailable.
        async with db.registry.connection("second") as conn, transaction(conn):
            await execute(
                conn,
                "delete from schema_migrations where version=(select max(version) "
                "from schema_migrations)",
            )
        db.registry.invalidate("second")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            models = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {minted.token}"}
            )
            assert models.status_code == 200
            data = {m["id"]: m for m in models.json()["data"]}
            assert "second" in data and data["second"]["glm_available"] is False
            assert data["second"]["glm_state"] == "needs_migration"
            revoked_mcp = await client.post(
                "/mcp/test", headers={"Authorization": f"Bearer {minted.token}"}, json={}
            )
            assert revoked_mcp.status_code == 401
            mcp_resp = await client.post(
                "/mcp/second", headers={"Authorization": f"Bearer {minted.token}"}, json={}
            )
            assert mcp_resp.status_code == 503
            assert mcp_resp.json()["error"] == "notebook_needs_migration"
            owner_mcp = await client.post(
                "/mcp/second", headers={"Authorization": "Bearer owner-secret"}, json={}
            )
            assert owner_mcp.status_code == 503
            assert owner_mcp.json()["error"] == "notebook_needs_migration"
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()


async def test_r1_mcp_silent_cache_always_verifies_secret_first(
    two_notebooks: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    db = two_notebooks
    minted = tokens.mint("standard")
    async with db.registry.connection("second") as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="second-only-reader", scopes=["read"]),
        )
    holder = {"Authorization": f"Bearer {minted.token}"}
    owner = {"Authorization": "Bearer owner-secret"}

    monkeypatch.setenv("GLM_MCP_PROBE_SECONDS", "0.15")
    monkeypatch.setenv("GLM_MCP_UNREACHABLE_SECONDS", "10")
    mcp_auth._silent.clear()

    orig_probe = db.registry.probe

    async def slow_second_probe(slug: str, *, force: bool = False, include_counts: bool = False):
        if slug == "second":
            await asyncio.sleep(0.35)
        return await orig_probe(slug, force=force, include_counts=include_counts)

    monkeypatch.setattr(db.registry, "probe", slow_second_probe)

    app = create_app(registry=db.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. Review scenario (R1): holder request 1 times out on probe("second") after verify,
            # populating _silent; request 2 immediately afterwards must still verify and return 200.
            r1 = await client.get("/v1/models", headers=holder)
            assert r1.status_code == 200
            assert any(
                m["id"] == "second" and m["glm_available"] is False for m in r1.json()["data"]
            )
            r2 = await client.get("/v1/models", headers=holder)
            assert r2.status_code == 200
            assert any(
                m["id"] == "second" and m["glm_available"] is False for m in r2.json()["data"]
            )

            # 2. Owner request fills _silent cache before holder's request; holder still verifies.
            mcp_auth._silent.clear()
            r_owner = await client.get("/v1/models", headers=owner)
            assert r_owner.status_code == 200
            assert "second" in mcp_auth._silent.get(db.registry, {})
            r_holder_after_owner = await client.get("/v1/models", headers=holder)
            assert r_holder_after_owner.status_code == 200
            assert any(
                m["id"] == "second" and m["glm_available"] is False
                for m in r_holder_after_owner.json()["data"]
            )

            # 3. Grant revoked while _silent holds "second": next request verifies first and 401s.
            async with db.registry.connection("second") as conn, transaction(conn):
                await tokens.revoke(conn, minted.id)
            assert "second" in mcp_auth._silent.get(db.registry, {})
            r_revoked = await client.get("/v1/models", headers=holder)
            assert r_revoked.status_code == 401
    finally:
        mcp_auth._silent.clear()
        await app.state.token_usage.close()
