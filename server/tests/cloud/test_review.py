"""Review regressions: lifecycle intent, useful errors, and nonblocking notebook lists."""

import asyncio
import hashlib
import json
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cloud_support import FakeCloud, Harness
from pydantic import SecretStr

from glm.api.app import create_app
from glm.api.routers import cloud as cloud_routes
from glm.cli.commands import cloud as cloud_commands
from glm.cli.main import app
from glm.cloud import client, errors
from glm.cloud.models import CloudConnection, CloudError
from glm.cloud.monitor import Autostart
from glm.cloud.service import database_name, request_shape
from glm.config import Settings
from glm.db import registry as registry_module
from glm.db.registry import DatabaseConfig, DatabaseRegistry


@pytest.mark.parametrize(
    "home,offering,expected",
    [
        ("new-service-region", True, True),
        ("us-sanjose-1", True, True),
        ("us-ashburn-1", False, False),
        ("us-sanjose-1", None, True),
        ("unavailable-region", None, False),
    ],
)
async def test_service_eligibility_wins(home: str, offering: bool | None, expected: bool) -> None:
    def versions(*args, **kwargs):
        if offering is None:
            raise TimeoutError("versions unavailable")
        return [SimpleNamespace(version="26ai", is_free_tier_enabled=offering)]

    api = client.OCIClient.__new__(client.OCIClient)
    api.name, api.config, api.options = "test", {"tenancy": "test"}, {}
    api.identity = SimpleNamespace(
        get_tenancy=lambda _: SimpleNamespace(data=SimpleNamespace(name="Test")),
        list_region_subscriptions=lambda _: [
            SimpleNamespace(is_home_region=True, region_name=home)
        ],
    )
    api._all = lambda function, *args, **kwargs: function(*args, **kwargs)
    api.sdk = SimpleNamespace(
        database=SimpleNamespace(
            DatabaseClient=lambda *args, **kwargs: SimpleNamespace(
                list_autonomous_db_versions=versions
            )
        ),
        limits=SimpleNamespace(
            LimitsClient=lambda *args, **kwargs: SimpleNamespace(
                get_resource_availability=lambda *args: SimpleNamespace(
                    data=SimpleNamespace(used=0, available=2)
                )
            )
        ),
    )
    info = await api.profile()
    assert info.eligible_26ai is expected
    assert info.eligibility_source.startswith("fallback" if offering is None else "service:")
    if offering is not None:
        assert "allowlist" not in info.eligibility_source


def test_readable_names_are_stable_and_distinct() -> None:
    for slug in ("research-notes", "a_b", "a-b", "ab", "x" * 63):
        readable = "".join(c for c in slug if c.isalnum())[:14].upper()
        suffix = hashlib.sha256(f"tenancy\0{slug}".encode()).hexdigest()[:8].upper()
        name = database_name("tenancy", slug)
        assert name == "GLM" + readable + suffix
        assert name.isalnum() and len(name) <= 25
        assert name != database_name("other-tenancy", slug)
    assert database_name("tenancy", "a_b") != database_name("tenancy", "a-b")


async def test_old_names_resume_by_tag(cloud: Harness) -> None:
    shape = request_shape("GLM" + "A" * 27, "demo", "tenancy")
    await cloud.api.create(shape, "test")
    cloud.files.ensure_secrets(existing_database=False)
    cloud.api.mutations.clear()
    result = await cloud.service.create("demo", "test", embedding="fake")
    assert result["database_name"] == shape["db_name"]
    assert "create" not in cloud.api.mutations
    assert (await cloud.service.registry.entries())["demo"].dsn == shape["db_name"].lower() + "_tp"


async def test_stop_intent_persists_before_failure_and_start_clears_it(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    path = cloud.service.registry.settings.databases_file
    text = path.read_text().replace(
        "[databases.demo.cloud]", "[databases.demo.cloud] # keep cloud comment"
    )
    path.write_text(text + "\n# unrelated comment\n")
    original = cloud.api.action
    observed = []

    async def fail(database_id: str, slug: str, action: str) -> None:
        table = tomllib.loads(path.read_text())["databases"]["demo"]["cloud"]
        observed.append(table["autostart"])
        raise RuntimeError("service temporarily unavailable")

    monkeypatch.setattr(cloud.api, "action", fail)
    with pytest.raises(CloudError, match="RuntimeError: service temporarily unavailable"):
        await cloud.service.change_state("demo", "stop")
    assert observed == [False]
    cloud.api.databases["db1"].lifecycle_state = "STOPPED"
    cloud.service.settings.cloud_autostart = True
    auto = Autostart(cloud.service.registry, cloud.service)
    assert not await auto.maybe_start("demo")
    assert not auto.next_attempt  # Refuse before any cloud get/start attempt.
    row = (await cloud.service.status("demo"))[0]
    assert "Stopped with glm cloud stop; run glm cloud start demo" in row.notices
    with pytest.raises(CloudError):
        await cloud.service.change_state("demo", "start")
    intent = (await cloud.service.registry.entries())["demo"].cloud
    assert intent is not None and intent.autostart is False
    monkeypatch.setattr(cloud.api, "action", original)
    # HTTP start is the same explicit intent reset as CLI start.
    cloud.service.registry.settings.auth_disabled = True
    monkeypatch.setattr(cloud_routes, "service", lambda request: cloud.service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=cloud.service.registry)),
        base_url="http://test",
    ) as http:
        response = await http.post("/api/v1/notebooks/demo/cloud/start")
    assert response.status_code == 200, response.text
    table = tomllib.loads(path.read_text())["databases"]["demo"]["cloud"]
    assert "autostart" not in table
    assert "# keep cloud comment" in path.read_text() and "# unrelated comment" in path.read_text()
    assert not cloud.service.registry._cloud_readiness


@pytest.mark.parametrize("state", ["STOPPED", "STARTING", "TERMINATING"])
async def test_cloud_race_cancels_real_stalled_connect_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    writers: list[asyncio.StreamWriter] = []

    def blackhole(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)

    server = await asyncio.start_server(blackhole, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    path = tmp_path / "databases.toml"
    config = DatabaseConfig(
        dsn=f"127.0.0.1:{port}/absent",
        user="X",
        password=SecretStr("unused"),
        cloud=CloudConnection(
            profile="test", region="test", database_id="db1", compartment_id="root", autostart=False
        ),
    )
    # The foundation permits literal test credentials; cloud's writer intentionally does not.
    path.write_text(
        "[databases.stalled]\ndsn=" + json.dumps(config.dsn) + '\nuser="X"\npassword="unused"\n'
        '[databases.stalled.cloud]\nprofile="test"\nregion="test"\ndatabase_id="db1"\ncompartment_id="root"\nautostart=false\n'
    )
    reg = DatabaseRegistry(
        Settings(
            databases_file=path,
            connect_timeout=10,
            query_timeout=0.2,
            readiness_ttl=0.3,
            auth_disabled=True,
        )
    )
    fake = FakeCloud()
    await fake.create(request_shape("GLMTEST", "stalled", "root"), "test")
    fake.databases["db1"].lifecycle_state = state

    async def get(database_id: str):
        return fake.databases[database_id].model_copy(deep=True)

    monkeypatch.setattr(fake, "get", get)
    calls = 0

    async def connect(*args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)  # A cold SDK/network hint that loses to any healthy cached SQL.
        return fake

    clock = 0.0
    monkeypatch.setattr(registry_module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(client, "connect", connect)
    monkeypatch.setenv("GLM_CLOUD_HINT_TIMEOUT", "0.5")
    try:
        started = time.monotonic()
        result = (await reg.list())[0]
        assert time.monotonic() - started < 0.8
        assert result.state == "unreachable" and result.cloud_state == state
        assert "stalled" not in reg._pools
        if state == "STOPPED":
            assert result.cloud_notice == "Stopped with glm cloud stop; run glm cloud start stalled"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=reg)), base_url="http://test"
        ) as http:
            response = await http.get("/api/v1/notebooks")
        assert response.json()["items"][0]["cloud_state"] == state
        assert calls == 1
        reg.invalidate("stalled")
        await reg.list()
        assert calls == 2
        clock += 0.35
        await reg.list()
        assert calls == 3
    finally:
        server.close()
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        await server.wait_closed()
        await reg.close()


async def test_healthy_sql_wins_without_waiting_for_cloud(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    calls = 0
    cancelled = asyncio.Event()

    async def slow(*args):
        nonlocal calls
        calls += 1
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.set()
        return cloud.api

    monkeypatch.setattr(client, "connect", slow)
    start = time.monotonic()
    assert (await cloud.service.registry.list())[0].state == "ready"
    assert time.monotonic() - start < 0.5
    assert cancelled.is_set()
    assert (await cloud.service.registry.list())[0].state == "ready"
    assert calls == 1


@pytest.mark.parametrize("operation", ["create", "start", "stop", "wallet", "delete"])
async def test_action_errors_redact_all_passwords(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from typer.testing import CliRunner

    await cloud.service.create("demo", "test", embedding="fake")
    secrets = cloud.files.known_passwords()
    message = "action failed " + " ".join(secrets) + "\nprivate second line"

    async def fail(*args, **kwargs):
        raise RuntimeError(message)

    if operation == "create":
        monkeypatch.setattr(cloud.api, "profile", fail)
        action = cloud.service.create("demo", "test", embedding="fake")
    elif operation == "wallet":
        monkeypatch.setattr(cloud.api, "wallet", fail)
        action = cloud.service.wallet("demo")
    elif operation == "delete":
        monkeypatch.setenv(
            "GLM_DATABASES_FILE", str(cloud.service.registry.settings.databases_file)
        )
        monkeypatch.setattr(cloud_commands, "service", lambda reg: cloud.service)
        monkeypatch.setattr(cloud.api, "terminate", fail)
        result = await asyncio.to_thread(
            CliRunner().invoke,
            app,
            [
                "cloud",
                "delete",
                "demo",
                "--confirm-database-name",
                cloud.api.databases["db1"].db_name,
            ],
        )
        assert result.exit_code == 1
        text = result.output
        assert "RuntimeError: action failed *** *** ***" in text
        assert all(secret not in text for secret in secrets)
        return
    else:
        cloud.api.databases["db1"].lifecycle_state = (
            "STOPPED" if operation == "start" else "AVAILABLE"
        )
        monkeypatch.setattr(cloud.api, "action", fail)
        action = cloud.service.change_state("demo", operation)
    with pytest.raises(CloudError) as caught:
        await action
    text = str(caught.value)
    assert "RuntimeError: action failed *** *** ***" in text and "second line" not in text
    assert all(secret not in text for secret in secrets)


async def test_service_error_fields_and_redaction_before_cap(cloud: Harness) -> None:
    sdk = pytest.importorskip("oci")
    cloud.files.ensure_secrets(existing_database=False)
    secrets = cloud.files.known_passwords()
    exc = sdk.exceptions.ServiceError(
        409,
        "LimitExceeded",
        {"opc-request-id": "request-123"},
        "retry shortly: " + " ".join(secrets),
        original_request="DO_NOT_USE_REQUEST",
    )

    def fail():
        raise exc

    with errors.secret_scope(cloud.files), pytest.raises(CloudError) as caught:
        await client.io_call(fail)
    text = str(caught.value)
    assert "HTTP 409 LimitExceeded; opc-request-id=request-123: retry shortly: *** *** ***" in text
    assert "opc-request-id=request-123" in text and "DO_NOT_USE_REQUEST" not in text
    detail = errors.detail(RuntimeError("x" * 280 + secrets[0] + "!" * 100), secrets)
    assert len(detail) == 300 and "***" in detail
    assert secrets[0][:5] not in detail
