from datetime import timedelta
from pathlib import Path

import oracledb
import pytest
from conftest import Sandbox, present
from oracledb import errors

from glm.api.app import create_app
from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import JsonObject, now
from glm.jobs.context import JobContext
from glm.jobs.worker import Worker
from glm.ops.doctor import Doctor
from glm.ops.settings import OpsSettings
from glm.store import jobs


def session_limit_error() -> oracledb.DatabaseError:
    return oracledb.DatabaseError(
        errors._Error(message="ORA-00018: maximum number of sessions exceeded", code=18)
    )


async def test_client_registries_use_a_smaller_configurable_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GLM_POOL_MAX", raising=False)
    monkeypatch.delenv("GLM_CLIENT_POOL_MAX", raising=False)
    client = DatabaseRegistry()
    service = create_app().state.registry
    try:
        assert client.settings.pool_max == 2
        assert service.settings.pool_max == 4
        monkeypatch.setenv("GLM_CLIENT_POOL_MAX", "3")
        configured = DatabaseRegistry()
        try:
            assert configured.settings.pool_max == 3
        finally:
            await configured.close()
    finally:
        await client.close()
        await service.close()


async def test_session_limit_returns_retry_after(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    db.registry.settings.auth_disabled = True
    await db.registry.close()

    async def refuse(conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        for path in ("/api/v1/notebooks/test", "/api/v1/notebooks"):
            response = await client.get(path)
            assert response.status_code == 503
            assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize("wrapped", [False, True])
async def test_direct_database_session_limit_uses_capacity_message(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, wrapped: bool
) -> None:
    import httpx

    from glm.cli.common import SESSION_LIMIT_MESSAGE

    db.registry.settings.auth_disabled = True
    await db.registry.close()

    async def refuse(conn) -> None:
        if wrapped:
            outer = oracledb.IntegrityError(errors._Error(message="ORA-00001", code=1))
            raise outer from session_limit_error()
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/notebooks/test/init", json={"title": "test", "embedding": "fake"}
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert SESSION_LIMIT_MESSAGE in response.json()["detail"]
    assert "ORA-00018" in response.json()["detail"]


async def test_openai_session_limit_uses_capacity_message(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from glm.answer.service import Answers
    from glm.cli.common import SESSION_LIMIT_MESSAGE

    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    app.state.answers = Answers(db.registry)

    async def refuse():
        raise session_limit_error()

    monkeypatch.setattr(app.state.answers.profiles, "listing", refuse)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/models")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert SESSION_LIMIT_MESSAGE in response.json()["error"]["message"]


@pytest.mark.parametrize("surface", ["dav", "mcp", "publisher"])
async def test_protocol_session_limit_returns_retry_after(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    import base64

    import httpx

    db.registry.settings.auth_disabled = False
    await db.registry.close()

    async def refuse(conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    if surface == "dav":
        path = "/dav/test/info.json"
        credential = "Basic " + base64.b64encode(b"user:example").decode()
    elif surface == "mcp":
        path = "/mcp/test"
        credential = "Bearer " + "a" * 64
    else:
        path = "/api/v1/notebooks/test/publish/documents/example"
        credential = "Bearer " + "glmi_" + "a" * 64
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(path, headers={"Authorization": credential})
    if surface in {"dav", "mcp"}:
        assert response.status_code == 401
        assert "retry-after" not in response.headers
        if surface == "dav":
            assert response.headers["www-authenticate"] == 'Basic realm="google-lm Joplin"'
            assert response.text == "The notebook address or the Joplin access token is not valid"
        else:
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.json()["error"] == "unauthorized"
        return
    assert response.status_code == 503
    assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize("operation", ["copy", "list", "revoke", "revoke_all"])
async def test_grant_operations_report_session_limit(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    import httpx

    db.registry.settings.auth_disabled = True
    await db.registry.close()

    async def refuse(conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    path = f"/api/v1/agent-tokens/{'0' * 26}/grants"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        if operation == "copy":
            response = await client.put(
                f"{path}/test", json={"copy_from": "test", "name": "example", "scopes": ["read"]}
            )
        elif operation == "list":
            response = await client.get(path)
        elif operation == "revoke":
            response = await client.delete(f"{path}/test")
        else:
            response = await client.delete(path)
    assert response.status_code == 503
    assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize("wrapped", [False, True])
def test_command_reports_session_limit_on_one_line(
    capsys: pytest.CaptureFixture[str], wrapped: bool
) -> None:
    import typer

    from glm.api.errors import DatabaseSessionLimit
    from glm.cli.common import run

    async def refuse(reg: DatabaseRegistry) -> None:
        if wrapped:
            raise DatabaseSessionLimit()
        raise session_limit_error()

    with pytest.raises(typer.Exit) as exc:
        run(refuse)
    assert exc.value.exit_code != 0
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and "try again later" in lines[0]


async def test_migrate_all_reports_capacity_once(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import tomlkit
    from typer.testing import CliRunner

    from glm.cli.main import app

    document = tomlkit.parse(db.path.read_text())
    document["databases"]["other"] = document["databases"][db.slug].unwrap()
    db.path.write_text(tomlkit.dumps(document))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    await db.registry.close()

    async def refuse(self, conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(DatabaseRegistry, "_session_init", refuse)
    result = await asyncio.to_thread(CliRunner().invoke, app, ["db", "migrate", "--all"])
    assert result.exit_code != 0
    lines = result.output.splitlines()
    assert len(lines) == 1 and "try again later" in lines[0]


async def test_session_limit_retries_last_job_attempt(db: Sandbox) -> None:
    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(conn, "session_limit_test", max_attempts=1)
        job = present(await jobs.claim(conn, "test-worker"))

    async def refuse(ctx: JobContext, payload: JsonObject) -> JsonObject:
        raise session_limit_error()

    worker = Worker(db.registry)
    worker.handlers["session_limit_test"] = refuse
    await worker._execute(db.slug, job)
    async with db.connection() as conn:
        result = present(await jobs.get(conn, queued.id))
    assert result.state == "queued"
    assert result.attempts == 0
    assert result.run_after > now()


async def test_worker_retries_recording_a_session_limit_after_capacity_returns(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.connection() as conn, transaction(conn):
        queued = await jobs.enqueue(conn, "session_limit_test", max_attempts=1)
        job = present(await jobs.claim(conn, "test-worker"))

    async def refuse(ctx: JobContext, payload: JsonObject) -> JsonObject:
        raise session_limit_error()

    original = jobs.retry_session_limit
    attempts = 0

    async def briefly_unavailable(conn, current, seconds=30) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise session_limit_error()
        await original(conn, current, seconds)

    monkeypatch.setattr(jobs, "retry_session_limit", briefly_unavailable)
    worker = Worker(db.registry)
    worker.handlers["session_limit_test"] = refuse
    # A heartbeat can have extended the database lease beyond the original claim value.
    job.lease_until = now() - timedelta(seconds=1)
    await worker._execute(db.slug, job)
    async with db.connection() as conn:
        result = present(await jobs.get(conn, queued.id))
    assert attempts == 2
    assert result.state == "queued" and result.attempts == 0


async def test_doctor_warns_above_eighty_percent_of_session_limit(db: Sandbox) -> None:
    doctor = Doctor(Settings(databases_file=db.path), OpsSettings(service_processes=6), db.registry)
    await doctor.database(db.slug, db.config, None, None)
    result = next(check for check in doctor.report.checks if check.id == "database.pool_budget")
    assert result.status == "warning"


async def test_doctor_counts_configured_clients_at_the_threshold(db: Sandbox) -> None:
    settings = Settings(databases_file=db.path, pool_max=4, client_pool_max=3)
    for clients, expected in ((1, "ok"), (2, "warning")):
        doctor = Doctor(
            settings, OpsSettings(service_processes=5, client_processes=clients), db.registry
        )
        await doctor.database(db.slug, db.config, None, None)
        result = next(check for check in doctor.report.checks if check.id == "database.pool_budget")
        assert result.status == expected


@pytest.mark.parametrize(
    "args",
    [
        ["create", "--notebook", "test"],
        ["grant", "0" * 26, "--from", "test", "--to", "test"],
        ["grants", "0" * 26],
        ["revoke", "0" * 26, "--notebook", "test"],
        ["revoke", "0" * 26, "--all"],
    ],
    ids=["create", "grant", "grants", "revoke-one", "revoke-all"],
)
async def test_agent_token_cli_reports_capacity(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    import asyncio

    from typer.testing import CliRunner

    from glm.cli.common import SESSION_LIMIT_MESSAGE
    from glm.cli.main import app

    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    await db.registry.close()

    async def refuse(self, conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(DatabaseRegistry, "_session_init", refuse)
    result = await asyncio.to_thread(CliRunner().invoke, app, ["agent-token", *args])
    assert result.exit_code != 0
    lines = [line for line in result.output.splitlines() if '"token"' not in line]
    assert len(lines) == 1
    assert SESSION_LIMIT_MESSAGE in lines[0]


@pytest.mark.parametrize("all_notebooks", [False, True])
async def test_archive_backup_cli_reports_capacity_per_notebook(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, all_notebooks: bool
) -> None:
    import asyncio

    import tomlkit
    from typer.testing import CliRunner

    from glm.cli.common import SESSION_LIMIT_MESSAGE
    from glm.cli.main import app

    if all_notebooks:
        document = tomlkit.parse(db.path.read_text())
        document["databases"]["other"] = document["databases"][db.slug].unwrap()
        db.path.write_text(tomlkit.dumps(document))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    await db.registry.close()

    async def refuse(self, conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(DatabaseRegistry, "_session_init", refuse)
    target = ["--all"] if all_notebooks else ["test"]
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["archive", "backup", *target, "--without-credentials", "--dir", str(tmp_path)],
    )
    assert result.exit_code != 0
    lines = result.output.splitlines()
    assert len(lines) == (2 if all_notebooks else 1)
    assert all(SESSION_LIMIT_MESSAGE in line for line in lines)


@pytest.mark.parametrize(
    "surface",
    [
        "sign-in",
        "sign-in-scoped",
        "me",
        "mcp",
        "models-token",
        "models-owner",
        "completions",
        "archive",
        "restore-state",
        "restore-events",
        "restore-start",
        "agent-create",
        "storage",
        "search",
    ],
)
async def test_capacity_response_on_global_and_archive_routes(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    import httpx
    from pydantic import SecretStr

    from glm.cli.common import SESSION_LIMIT_MESSAGE

    db.registry.settings.auth_disabled = surface in {
        "models-owner",
        "completions",
        "archive",
        "restore-state",
        "restore-events",
        "restore-start",
        "agent-create",
        "storage",
        "search",
    }
    db.registry.settings.owner_token = SecretStr("owner-test")
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        archive = b""
        if surface == "restore-start":
            exported = await client.get("/api/v1/notebooks/test/archive")
            assert exported.status_code == 200
            archive = exported.content
        await db.registry.close()

        async def refuse(conn) -> None:
            raise session_limit_error()

        monkeypatch.setattr(db.registry, "_session_init", refuse)
        bearer = {"Authorization": "Bearer " + "x" * 64}
        if surface in {"sign-in", "sign-in-scoped"}:
            body = {"token": "x" * 64}
            if surface == "sign-in-scoped":
                body["notebook"] = "test"
            response = await client.post("/api/v1/session", json=body)
        elif surface == "me":
            response = await client.get("/api/v1/me/notebooks", headers=bearer)
        elif surface == "mcp":
            response = await client.post("/mcp", headers=bearer, json={})
        elif surface.startswith("models"):
            response = await client.get(
                "/v1/models", headers=bearer if surface.endswith("token") else {}
            )
        elif surface == "completions":
            response = await client.post("/v1/chat/completions", json={})
        elif surface == "archive":
            response = await client.get("/api/v1/notebooks/test/archive")
        elif surface == "restore-state":
            response = await client.get("/api/v1/notebooks/test/archive/restore")
        elif surface == "restore-events":
            response = await client.get("/api/v1/notebooks/test/archive/restore/events")
        elif surface == "restore-start":
            response = await client.post("/api/v1/notebooks/test/archive/restore", content=archive)
        elif surface == "storage":
            response = await client.get("/api/v1/notebook-storage")
        elif surface == "search":
            response = await client.post("/api/v1/search", json={"query": "test", "mode": "text"})
        else:
            response = await client.post(
                "/api/v1/agent-tokens",
                json={"name": "agent", "grants": [{"notebook": "test", "scopes": ["read"]}]},
            )
    if surface in {"mcp", "models-token"}:
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert "retry-after" not in response.headers
        error = response.json()["error"]
        assert (error if surface == "mcp" else error["code"]) == "unauthorized"
        assert SESSION_LIMIT_MESSAGE not in response.text
        return
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    has_message = SESSION_LIMIT_MESSAGE in response.text
    assert has_message


async def test_existing_browser_session_reports_capacity(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from glm.dto import TokenCreate
    from glm.store import tokens

    db.registry.settings.auth_disabled = False
    minted = tokens.mint("standard")
    async with db.connection() as conn, transaction(conn):
        await tokens.insert_grant(
            conn,
            token_id=minted.id,
            token_hash=minted.token_hash,
            kind="standard",
            value=TokenCreate(name="browser", scopes=["read"]),
        )
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="https://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        signed_in = await client.post("/api/v1/session", json={"token": minted.token})
        assert signed_in.status_code == 200
        await db.registry.close()

        async def refuse(conn) -> None:
            raise session_limit_error()

        monkeypatch.setattr(db.registry, "_session_init", refuse)
        response = await client.get("/api/v1/session")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


async def test_wrapped_session_limit_survives_registry_formatting(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    db.registry.settings.auth_disabled = False
    await db.registry.close()

    async def refuse(conn) -> None:
        inner = oracledb.DatabaseError(
            errors._Error(message="ORA-12516: listener busy", code=12516)
        )
        raise oracledb.OperationalError("DPY-6005: cannot connect") from inner

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/v1/notebooks/test", headers={"Authorization": "Bearer " + "x" * 64}
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    "path",
    ["/api/v1/notebooks/test/artifacts/feed.xml", "/api/v1/notebooks/test/artifacts/feed/a/audio"],
    ids=["feed", "audio"],
)
async def test_feed_session_limit_sends_retry_after(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    import httpx

    await db.registry.close()

    async def refuse(conn) -> None:
        raise session_limit_error()

    monkeypatch.setattr(db.registry, "_session_init", refuse)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.request(method, path, params={"token": "x" * 20})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
