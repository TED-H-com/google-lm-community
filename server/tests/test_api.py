import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox
from pydantic import SecretStr
from starlette.exceptions import HTTPException

from glm.api.app import create_app
from glm.api.sse import Event, stream
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import transaction
from glm.store import jobs


def assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    assert set(response.json()) == {"type", "title", "status", "detail", "code"}
    assert response.json()["code"] == code


async def test_api_auth_and_endpoints(db: Sandbox) -> None:
    db.registry.settings.owner_token = SecretStr("owner-test-token")
    db.registry.settings.auth_disabled = False
    app = create_app(registry=db.registry)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/health")).json() == {"status": "ok"}
        assert_problem(await client.get("/api/v1/notebooks"), 401, "unauthorized")
        client.headers["Authorization"] = "Bearer owner-test-token"
        listing = await client.get("/api/v1/notebooks")
        assert listing.json()["items"][0]["state"] == "ready"
        detail = await client.get("/api/v1/notebooks/test")
        assert detail.status_code == 200 and detail.json()["created_at"].endswith("Z")
        patched = await client.patch(
            "/api/v1/notebooks/test", json={"title": "繁體研究", "settings": {"a": 1}}
        )
        assert patched.json()["title"] == "繁體研究"
        assert patched.json()["settings"]["a"] == 1
        assert (await client.get("/api/v1/notebooks/test/stats")).status_code == 200
        invalid = await client.patch("/api/v1/notebooks/test", json={"title": ""})
        assert_problem(invalid, 422, "validation_error")
        assert_problem(
            await client.get("/api/v1/notebooks/test/jobs?limit=0"), 422, "validation_error"
        )
        assert_problem(
            await client.get("/api/v1/notebooks/test/jobs?cursor=bad"), 422, "validation_error"
        )
        assert_problem(await client.get("/api/v1/notebooks/missing"), 404, "notebook_not_found")
        async with db.connection() as conn, transaction(conn):
            queued = await jobs.enqueue(conn, "noop", {"integer": 1, "nested": [2.5, True]})
        assert (await client.get("/api/v1/notebooks/test/jobs")).json()["items"][0][
            "id"
        ] == queued.id
        detail = await client.get(f"/api/v1/notebooks/test/jobs/{queued.id}")
        assert detail.status_code == 200
        assert detail.json()["payload"] == {"integer": 1, "nested": [2.5, True]}
        assert (await client.post(f"/api/v1/notebooks/test/jobs/{queued.id}/cancel")).json()[
            "state"
        ] == "cancelled"
        assert_problem(
            await client.get("/api/v1/notebooks/test/jobs/00000000000000000000000000"),
            404,
            "not_found",
        )
        issued = await client.post(
            "/api/v1/notebooks/test/tokens", json={"name": "reader", "scopes": ["read"]}
        )
        assert issued.status_code == 201, issued.text
        token = issued.json()
        listed = (await client.get("/api/v1/notebooks/test/tokens")).json()
        assert "token" not in json.dumps(listed) and "token_hash" not in json.dumps(listed)
        client.headers["Authorization"] = f"Bearer {token['token']}"
        assert (await client.get("/api/v1/notebooks/test")).status_code == 200
        assert_problem(
            await client.patch("/api/v1/notebooks/test", json={"title": "denied"}),
            403,
            "insufficient_scope",
        )
        assert_problem(await client.get("/api/v1/notebooks/test/tokens"), 403, "insufficient_scope")
        assert_problem(await client.get("/api/v1/notebooks"), 401, "unauthorized")
        client.headers["Authorization"] = "Bearer owner-test-token"
        revoked = await client.delete(f"/api/v1/notebooks/test/tokens/{token['record']['id']}")
        assert revoked.status_code == 200 and revoked.json()["revoked_at"]
        client.headers["Authorization"] = f"Bearer {token['token']}"
        assert_problem(await client.get("/api/v1/notebooks/test"), 401, "unauthorized")
        spec = app.openapi()
        assert spec["paths"]["/api/v1/notebooks/{nb}"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert (
            "application/problem+json"
            in spec["paths"]["/api/v1/notebooks/{nb}"]["get"]["responses"]["422"]["content"]
        )


async def test_http_exception_headers_are_kept(db: Sandbox) -> None:
    app = create_app(registry=db.registry)

    @app.get("/api/v1/synthetic-http-headers")
    async def synthetic_http_headers() -> None:
        raise HTTPException(
            status_code=401,
            detail="sign in",
            headers={"WWW-Authenticate": 'Bearer realm="notebook"', "Retry-After": "9"},
        )

    app.router.routes.insert(0, app.router.routes.pop())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        method = await client.post("/api/v1/health")
        supplied = await client.get("/api/v1/synthetic-http-headers")
    assert method.status_code == 405
    assert method.headers["content-type"] == "application/problem+json"
    assert "GET" in method.headers.get("allow", "")
    assert supplied.status_code == 401
    assert supplied.headers["www-authenticate"] == 'Bearer realm="notebook"'
    assert supplied.headers["retry-after"] == "9"


async def test_missing_notebook_configuration_is_unavailable(
    db: Sandbox, caplog: pytest.LogCaptureFixture
) -> None:
    variable = "GLM_UNSET_NOTEBOOK_PASSWORD"
    with db.path.open("a") as file:
        file.write(
            f'\n[databases.unconfigured]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            f'password_env="{variable}"\n'
        )
    db.registry.settings.auth_disabled = True
    app = create_app(registry=db.registry)
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        init = await client.post(
            "/api/v1/notebooks/unconfigured/init",
            json={"title": "x", "embedding": "fake"},
        )
        migrate = await client.post("/api/v1/notebooks/unconfigured/migrate")
    for response in (init, migrate):
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "notebook_configuration_unavailable"
        assert variable not in response.text
    assert variable in caplog.text
    wallet_variable = "GLM_UNSET_WALLET_PASSWORD"
    with db.path.open("a") as file:
        file.write(
            f'\n[databases.wallet]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            f'password_env="{db.config.password_env}"\nwallet_dir="/tmp/unused-wallet"\n'
            f'wallet_password_env="{wallet_variable}"\n'
        )
    caplog.clear()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        wallet = await client.post(
            "/api/v1/notebooks/wallet/init",
            json={"title": "x", "embedding": "fake"},
        )
    assert wallet.status_code == 503, wallet.text
    assert wallet.json()["code"] == "notebook_configuration_unavailable"
    assert wallet_variable not in wallet.text
    assert wallet_variable in caplog.text


@pytest.mark.parametrize("method", ["probe", "inspect"])
async def test_probe_preserves_missing_notebook_configuration(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    variable = "GLM_UNSET_NOTEBOOK_PASSWORD_A16"
    monkeypatch.delenv(variable, raising=False)
    with raw_db.path.open("a") as file:
        file.write(
            '\n[databases.unconfigured]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            f'password_env="{variable}"\n'
        )
    with pytest.raises(MissingNotebookConfiguration):
        if method == "probe":
            await raw_db.registry.probe("unconfigured", force=True)
        else:
            await raw_db.registry._inspect("unconfigured")


async def test_cloud_hint_does_not_hide_missing_notebook_configuration(
    raw_db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.cloud.models import CloudConnection

    variable = "GLM_UNSET_NOTEBOOK_PASSWORD_A16"
    monkeypatch.delenv(variable, raising=False)
    with raw_db.path.open("a") as file:
        file.write(
            '\n[databases.unconfigured]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            f'password_env="{variable}"\n'
        )
    config = (await raw_db.registry.entries())["unconfigured"].model_copy(
        update={
            "cloud": CloudConnection(
                profile="DEFAULT",
                region="us-ashburn-1",
                database_id="ocid1.autonomousdatabase.oc1..x",
                compartment_id="ocid1.compartment.oc1..x",
                autostart=False,
            )
        }
    )

    async def stopped_hint(slug: str, config: object) -> tuple[str, str]:
        return "STOPPED", "stopped"

    monkeypatch.setattr(raw_db.registry, "_cloud_hint", stopped_hint)
    with pytest.raises(MissingNotebookConfiguration):
        await raw_db.registry._list_entry("unconfigured", config)
    info = await raw_db.registry._list_one("unconfigured", config)
    assert info is not None
    assert info.error == "notebook_configuration_unavailable"
    assert info.cloud_state == "STOPPED" and info.cloud_notice == "stopped"
    assert info.cloud_stop_reason == "manual"

    async def slow_hint(slug: str, config: object) -> tuple[str, str]:
        await asyncio.sleep(5)
        return "STOPPED", "stopped"

    from glm.db import registry as registry_module

    monkeypatch.setattr(registry_module, "LIST_DEADLINE_SECONDS", 0.1)
    monkeypatch.setattr(raw_db.registry, "_cloud_hint", slow_hint)
    info = await asyncio.wait_for(raw_db.registry._list_one("unconfigured", config), 0.5)
    assert info is not None and info.error == "notebook_configuration_unavailable"


@pytest.mark.parametrize(
    "surface",
    [
        "notebook",
        "archive",
        "restore",
        "events",
        "mcp",
        "openai",
        "models",
        "models_token",
        "dav",
        "publish",
        "feed",
        "sign_in",
        "sign_in_global",
        "me",
        "listing",
        "storage",
        "search",
        "agent_create",
        "agent_revoke",
        "agent_copy",
        "agent_list",
        "agent_revoke_all",
    ],
)
async def test_configuration_error_survives_api_routes(
    raw_db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    from glm.answer.service import Answers
    from glm.llm.profiles import Profiles
    from glm.llm.settings import ModelSettings

    variable = "GLM_UNSET_NOTEBOOK_PASSWORD_A16"
    monkeypatch.delenv(variable, raising=False)
    with raw_db.path.open("a") as file:
        file.write(
            '\n[databases.unconfigured]\ndsn="127.0.0.1:1/absent"\nuser="X"\n'
            f'password_env="{variable}"\n'
        )
    raw_db.registry.settings.auth_disabled = True
    model_file = tmp_path / "models.toml"
    model_file.write_text('[profiles.fake]\nprovider="fake"\n[defaults]\nchat="fake"\n')
    app = create_app(registry=raw_db.registry)
    app.state.answers = Answers(raw_db.registry, Profiles(ModelSettings(models_file=model_file)))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        base = "/api/v1/notebooks/unconfigured"
        if surface == "notebook":
            response = await client.get(base)
        elif surface == "archive":
            response = await client.get(f"{base}/archive")
        elif surface == "restore":
            response = await client.get(f"{base}/archive/restore")
        elif surface == "events":
            response = await client.get(f"{base}/archive/restore/events")
        elif surface == "mcp":
            response = await client.post("/mcp/unconfigured", json={})
        elif surface == "openai":
            response = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test"},
                json={"model": "unconfigured", "messages": [{"role": "user", "content": "hi"}]},
            )
        elif surface == "models":
            response = await client.get("/v1/models")
        elif surface == "models_token":
            raw_db.registry.settings.auth_disabled = False
            response = await client.get(
                "/v1/models", headers={"Authorization": "Bearer " + "x" * 64}
            )
        elif surface == "dav":
            response = await client.get("/dav/unconfigured", auth=httpx.BasicAuth("user", "test"))
        elif surface == "publish":
            response = await client.put(
                f"{base}/publish/documents/key", headers={"Authorization": "Bearer glmi_test"}
            )
        elif surface == "feed":
            response = await client.get(f"{base}/artifacts/feed.xml", params={"token": "x" * 20})
        elif surface == "sign_in":
            response = await client.post(
                "/api/v1/session", json={"token": "x" * 64, "notebook": "unconfigured"}
            )
        elif surface == "sign_in_global":
            response = await client.post("/api/v1/session", json={"token": "x" * 64})
        elif surface == "me":
            raw_db.registry.settings.auth_disabled = False
            response = await client.get(
                "/api/v1/me/notebooks", headers={"Authorization": "Bearer " + "x" * 64}
            )
        elif surface == "listing":
            response = await client.get("/api/v1/notebooks")
        elif surface == "storage":
            response = await client.get("/api/v1/notebook-storage")
        elif surface == "search":
            response = await client.post(
                "/api/v1/search",
                json={"query": "word", "mode": "text", "notebooks": ["unconfigured"]},
            )
        elif surface == "agent_create":
            response = await client.post(
                "/api/v1/agent-tokens",
                json={
                    "name": "holder",
                    "grants": [{"notebook": "unconfigured", "scopes": ["read"]}],
                },
            )
        elif surface == "agent_revoke":
            response = await client.delete(f"/api/v1/agent-tokens/{'0' * 26}/grants/unconfigured")
        elif surface == "agent_list":
            response = await client.get(f"/api/v1/agent-tokens/{'0' * 26}/grants")
        elif surface == "agent_revoke_all":
            response = await client.delete(f"/api/v1/agent-tokens/{'0' * 26}/grants")
        else:
            response = await client.put(
                f"/api/v1/agent-tokens/{'0' * 26}/grants/test",
                json={"copy_from": "unconfigured", "name": "holder", "scopes": ["read"]},
            )

        if surface in {"dav", "models_token"}:
            # Protocol credentials that could not be verified reveal no availability.
            assert response.status_code == 401
            assert "retry-after" not in response.headers
            assert variable not in response.text
            if surface == "dav":
                assert response.headers["www-authenticate"] == 'Basic realm="google-lm Joplin"'
                assert (
                    response.text == "The notebook address or the Joplin access token is not valid"
                )
            else:
                assert response.headers["www-authenticate"] == "Bearer"
                assert response.json()["error"]["code"] == "unauthorized"
            return
        if surface == "listing":
            assert response.status_code == 200, response.text
            item = next(i for i in response.json()["items"] if i["slug"] == "unconfigured")
            code = item["error"]
        elif surface == "storage":
            assert response.status_code == 200, response.text
            assert response.json()["unconfigured"] is None
            code = response.headers.get("X-GLM-Notebook-Error")
            headers = app.openapi()["paths"]["/api/v1/notebook-storage"]["get"]["responses"]["200"][
                "headers"
            ]
            assert "X-GLM-Notebook-Error" in headers
        elif surface == "models":
            assert response.status_code == 200, response.text
            item = next(i for i in response.json()["data"] if i["id"] == "unconfigured")
            code = "notebook_" + item["glm_state"]
        elif surface == "search":
            assert response.status_code == 200, response.text
            code = response.json()["notebooks"][0]["code"]
        elif surface == "agent_create":
            assert response.status_code == 200, response.text
            code = response.json()["items"][0]["error"]["code"]
        elif surface == "agent_list":
            assert response.status_code == 200, response.text
            item = next(i for i in response.json()["failures"] if i["notebook"] == "unconfigured")
            code = item["code"]
        elif surface == "agent_revoke_all":
            assert response.status_code == 200, response.text
            item = next(i for i in response.json()["items"] if i["notebook"] == "unconfigured")
            code = item["error"]["code"]
        else:
            assert response.status_code == 503, response.text
            body = response.json()
            code = (
                body["error"]["code"]
                if surface == "openai"
                else body.get("code", body.get("error"))
            )
        assert code == "notebook_configuration_unavailable"
        assert variable not in response.text
        if surface in {
            "notebook",
            "archive",
            "restore",
            "events",
            "mcp",
            "openai",
            "models",
            "publish",
            "feed",
            "sign_in",
            "sign_in_global",
            "me",
            "agent_revoke",
            "agent_copy",
        }:
            assert "筆記本" in response.text
        elif surface == "agent_create":
            assert "筆記本" in response.json()["items"][0]["error"]["detail"]
        elif surface == "agent_revoke_all":
            failed = next(i for i in response.json()["items"] if i["notebook"] == "unconfigured")
            assert "筆記本" in failed["error"]["detail"]

        if surface == "notebook":
            async with raw_db.registry.connection("test"):
                pass
            with raw_db.path.open("a") as file:
                file.write(
                    f"\n[databases.alias]\ndsn={json.dumps(raw_db.config.dsn)}\n"
                    f'user={json.dumps(raw_db.config.user)}\npassword_env="{variable}"\n'
                )
            alias = await client.post(
                "/api/v1/notebooks/alias/init", json={"title": "x", "embedding": "fake"}
            )
            assert_problem(alias, 503, "notebook_configuration_unavailable")


@pytest.mark.parametrize("endpoint", ["init", "migrate"])
@pytest.mark.parametrize("setting", ["password_file", "wallet_password_file"])
@pytest.mark.parametrize("condition", ["missing", "unreadable", "invalid_utf8"])
async def test_credential_file_errors_are_configuration_errors(
    raw_db: Sandbox,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    endpoint: str,
    setting: str,
    condition: str,
) -> None:
    path = tmp_path / "credential"
    if condition == "unreadable":
        path.write_text("test")
        path.chmod(0)
    elif condition == "invalid_utf8":
        path.write_bytes(b"\xff")
    config = f"{setting}={json.dumps(str(path))}\n"
    if setting == "wallet_password_file":
        config += (
            f'password_env="{raw_db.config.password_env}"\nwallet_dir={json.dumps(str(tmp_path))}\n'
        )
    with raw_db.path.open("a") as file:
        file.write('\n[databases.unconfigured]\ndsn="127.0.0.1:1/absent"\nuser="X"\n' + config)
    raw_db.registry.settings.auth_disabled = True
    caplog.set_level(logging.WARNING)
    app = create_app(registry=raw_db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-GLM-Request": "1"},
    ) as client:
        response = await client.post(
            f"/api/v1/notebooks/unconfigured/{endpoint}",
            json={"title": "x", "embedding": "fake"} if endpoint == "init" else None,
        )
        detail = await client.get("/api/v1/notebooks/unconfigured")
        archive = await client.get("/api/v1/notebooks/unconfigured/archive")
    for result in (response, detail, archive):
        assert_problem(result, 503, "notebook_configuration_unavailable")
        assert str(path) not in result.text
    assert str(path) in caplog.text


async def test_api_init_unreachable_and_disabled(raw_db: Sandbox, caplog) -> None:
    raw_db.registry.settings.auth_disabled = True
    app = create_app(registry=raw_db.registry)
    with raw_db.path.open("a") as file:
        file.write('\n[databases.offline]\ndsn="127.0.0.1:1/absent"\nuser="X"\npassword="unused"\n')
    async with app.router.lifespan_context(app):
        assert "GLM_AUTH_DISABLED" in caplog.text
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert_problem(
                await client.get("/api/v1/notebooks/test"), 409, "database_uninitialized"
            )
            assert_problem(
                await client.get("/api/v1/notebooks/offline"), 503, "database_unreachable"
            )
            listing = (await client.get("/api/v1/notebooks")).json()
            assert {i["state"] for i in listing["items"]} == {"uninitialized", "unreachable"}
            initialized = await client.post(
                "/api/v1/notebooks/test/init", json={"title": "API", "embedding": "fake"}
            )
            assert initialized.status_code == 200, initialized.text
            again = await client.post(
                "/api/v1/notebooks/test/init", json={"title": "API", "embedding": "fake"}
            )
            assert again.json()["id"] == initialized.json()["id"]


async def test_sse_heartbeat_disconnect() -> None:
    from starlette.requests import Request

    disconnect = asyncio.Event()
    closed = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    request = Request({"type": "http"}, receive=receive)

    async def events():
        try:
            yield Event("answer", {"text": "中文"})
            await asyncio.sleep(20)
        finally:
            closed.set()

    response = stream(request, events(), heartbeat_seconds=0.01)
    iterator = aiter(response.body_iterator)
    assert "event: answer" in str(await anext(iterator))
    assert "heartbeat" in str(await anext(iterator))
    disconnect.set()
    async for _ in iterator:
        pass
    assert closed.is_set()
