import asyncio
import importlib
import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from cloud_support import Harness
from pydantic import SecretStr
from typer.testing import CliRunner

from glm.api.app import create_app
from glm.api.routers import cloud as cloud_routes
from glm.cli.commands import cloud as cloud_commands
from glm.cli.main import app
from glm.cloud import client
from glm.cloud.models import CloudConnection, CloudError
from glm.config import Settings
from glm.db import registry_file
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.dto import TokenCreate
from glm.store import tokens


async def test_owner_api(cloud: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    reg = cloud.service.registry
    reg.settings.owner_token = SecretStr("owner-test-value")
    reg.settings.auth_disabled = False
    monkeypatch.setattr(cloud_routes, "service", lambda request: cloud.service)
    async with reg.connection("demo") as conn:
        token = await tokens.create(
            conn, TokenCreate(name="not-owner", scopes=["read", "write", "jobs"])
        )
        await conn.commit()
    application = create_app(registry=reg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as http:
        for path in ("/api/v1/cloud/profiles", "/api/v1/cloud/databases"):
            for credential in (None, token.token):
                response = await http.get(
                    path, headers={"Authorization": f"Bearer {credential}"} if credential else {}
                )
                assert response.status_code == 401
            response = await http.get(path, headers={"Authorization": "Bearer owner-test-value"})
            assert response.status_code == 200 and response.json()["items"]
            assert response.json()["next_cursor"] is None
        cloud.api.databases["db1"].lifecycle_state = "STOPPED"
        path = "/api/v1/notebooks/demo/cloud/start"
        # A notebook's bearer token is not the owner's credential and is not looked up here.
        for credential in (token.token, "not-a-token", None):
            refused = await http.post(
                path, headers={"Authorization": f"Bearer {credential}"} if credential else {}
            )
            assert refused.status_code == 401
        response = await http.post(path, headers={"Authorization": "Bearer owner-test-value"})
        assert response.status_code == 200 and response.json()["lifecycle_state"] == "AVAILABLE"
        cloud.api.databases["db1"].tags = {}
        response = await http.post(path, headers={"Authorization": "Bearer owner-test-value"})
        assert response.status_code == 409 and response.headers["content-type"].startswith(
            "application/problem+json"
        )
        spec = application.openapi()
        assert all(
            "delete" not in path and "wallet" not in path
            for path in spec["paths"]
            if "cloud" in path
        )
        assert all(
            cloud.files.read_secret(name) not in json.dumps(spec)
            for name in ("admin_password", "app_password", "wallet_password")
        )


async def test_start_cli_prints_paid_refusal(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    database = cloud.api.databases["db1"]
    database.lifecycle_state = "STOPPED"
    database.is_free_tier = False
    monkeypatch.setenv("GLM_DATABASES_FILE", str(cloud.service.registry.settings.databases_file))
    monkeypatch.setattr(cloud_commands, "service", lambda reg: cloud.service)

    result = await asyncio.to_thread(CliRunner().invoke, app, ["cloud", "start", "demo"])
    assert result.exit_code == 1
    assert result.stderr.strip() == (
        "Error: Database is not Always Free; pass --allow-paid or allow_paid=true to start it"
        " / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true"
    )
    assert "start" not in cloud.api.mutations


async def test_delete_cli_confirmation_ownership_and_cleanup(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    monkeypatch.setenv("GLM_DATABASES_FILE", str(cloud.service.registry.settings.databases_file))
    monkeypatch.setattr(cloud_commands, "service", lambda reg: cloud.service)
    runner = CliRunner()
    value = cloud.api.databases["db1"]

    async def invoke(name: str):
        return await asyncio.to_thread(
            runner.invoke, app, ["cloud", "delete", "demo", "--confirm-database-name", name]
        )

    assert (await invoke(value.db_name.lower())).exit_code == 1
    value.tags = {}
    assert (await invoke(value.db_name)).exit_code == 1
    assert "delete" not in cloud.api.mutations
    assert cloud.files.secrets.exists()
    value.tags = {"google-lm-slug": "demo"}
    result = await invoke(value.db_name)
    assert result.exit_code == 0, result.output
    assert "delete" in cloud.api.mutations
    assert not cloud.files.secrets.exists() and not cloud.files.wallet.exists()
    assert "demo" not in await cloud.service.registry.entries()


async def test_listing_hint_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CLOUD_HINT_TIMEOUT", "0.02")
    monkeypatch.delenv("GLM_MISSING_SECRET", raising=False)
    config = DatabaseConfig(
        dsn="unused",
        user="GLMAPP",
        password_env="GLM_MISSING_SECRET",
        cloud=CloudConnection(
            profile="test", region="test", database_id="id", compartment_id="root"
        ),
    )
    path = tmp_path / "registry.toml"
    registry_file.update(path, "stopped", config, expected=None)
    reg = DatabaseRegistry(Settings(databases_file=path))

    async def slow(*args):
        await asyncio.sleep(2)
        raise AssertionError("deadline failed")

    monkeypatch.setattr(client, "connect", slow)
    try:
        began = time.monotonic()
        result = await reg.list()
        assert time.monotonic() - began < 0.2
        assert result[0].state == "unreachable" and result[0].cloud_state == "UNKNOWN"
        assert result[0].error == "notebook_configuration_unavailable"
        assert "cloud status stopped" in (result[0].cloud_notice or "")
        application = create_app(registry=reg)
        reg.settings.auth_disabled = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as http:
            response = await http.get("/api/v1/notebooks")
            assert response.json()["items"][0]["cloud_state"] == "UNKNOWN"
            assert response.json()["items"][0]["error"] == "notebook_configuration_unavailable"
    finally:
        await reg.close()


def test_sdk_is_lazy() -> None:
    result = subprocess.run(
        [
            "python",
            "-c",
            "import sys; import glm.cli.main; import glm.api.app; assert 'oci' not in sys.modules",
        ],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr.decode()


async def test_sdk_errors_redact_request_data(tmp_path: Path) -> None:
    from glm.cloud.errors import secret_scope
    from glm.cloud.files import PrivateFiles

    files = PrivateFiles(tmp_path, "demo")
    files.ensure_secrets(existing_database=False)
    (files.secrets / "admin_password").write_text("DO_NOT_PRINT")

    def fail() -> None:
        raise ValueError("admin_password=DO_NOT_PRINT")

    with secret_scope(files), pytest.raises(CloudError) as caught:
        await client.io_call(fail)
    assert "DO_NOT_PRINT" not in str(caught.value)


def test_sdk_request_model_and_wallet_shape() -> None:
    sdk = pytest.importorskip("oci")
    from glm.cloud.service import request_shape

    request = request_shape("GLMABC", "demo", "root")
    model = sdk.database.models.CreateAutonomousDatabaseDetails(**request)
    assert sdk.util.to_dict(model)["compute_count"] == 2
    assert model.attribute_map["data_storage_size_in_gbs"] == "dataStorageSizeInGBs"
    wallet = sdk.database.models.GenerateAutonomousDatabaseWalletDetails(
        password="test", generate_type="SINGLE"
    )
    assert wallet.generate_type == "SINGLE"
    module = importlib.import_module("oci.database.models.autonomous_db_version_summary")
    assert "is_free_tier_enabled" in module.AutonomousDbVersionSummary().attribute_map


async def test_real_sdk_mutation_contracts_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from cloud_support import GzipWalletStream, wallet_zip

    from glm.cloud.files import PrivateFiles
    from glm.cloud.service import request_shape
    from glm.cloud.settings import CloudSettings

    sdk = pytest.importorskip("oci")
    config = {
        "region": "us-ashburn-1",
        "key_file": "unused",
        "fingerprint": ":".join(["aa"] * 16),
        "user": "ocid1.user.oc1.." + "a" * 60,
        "tenancy": "ocid1.tenancy.oc1.." + "a" * 60,
    }
    real = sdk.database.DatabaseClient(
        config, signer=object(), retry_strategy=sdk.retry.NoneRetryStrategy()
    )
    value = sdk.database.models.AutonomousDatabase(
        id="db1",
        compartment_id="root",
        display_name="google-lm-demo",
        db_name="GLMABC",
        db_version="26ai",
        lifecycle_state="AVAILABLE",
        is_free_tier=True,
        freeform_tags={"google-lm-slug": "demo"},
    )
    calls = []
    stream = GzipWalletStream(wallet_zip())

    def call_api(resource_path, method, **kwargs):
        calls.append((resource_path, method, kwargs))
        if "generateWallet" in resource_path:
            return SimpleNamespace(data=stream, headers={"Content-Encoding": "gzip"})
        return SimpleNamespace(data=value, headers={"etag": "revision-1"})

    monkeypatch.setattr(real.base_client, "call_api", call_api)
    api = client.OCIClient.__new__(client.OCIClient)
    api.sdk, api.db = sdk, real
    api.settings = CloudSettings(cloud_config_dir=tmp_path)
    api.name, api.region = "test", "us-ashburn-1"
    await api.create(request_shape("GLMABC", "demo", "root"), "stable-token")
    assert calls[-1][2]["header_params"]["opc-retry-token"] == "stable-token"
    await api.action("db1", "demo", "start")
    assert calls[-1][0].endswith("/actions/start")
    assert calls[-1][2]["header_params"]["if-match"] == "revision-1"
    await api.action("db1", "demo", "stop")
    assert calls[-1][0].endswith("/actions/stop")
    assert not b"".join(stream.raw.stream(1024)).startswith(b"PK")
    downloaded = await api.wallet("db1", "demo", "private-test")
    files = PrivateFiles(tmp_path, "demo")
    files.install_wallet(downloaded)
    assert files.wallet_ready() and stream.closed and stream.decoding == [False, True]
    stream = GzipWalletStream(b"not a zip file")
    with pytest.raises(CloudError, match="Wallet download is not a zip archive"):
        await api.wallet("db1", "demo", "private-test")
    assert stream.closed
    stream = GzipWalletStream(b"PK\x03\x04" + b"x" * (16 * 1024 * 1024))
    with pytest.raises(CloudError, match="exceeds 16 MiB"):
        await api.wallet("db1", "demo", "private-test")
    assert stream.closed
    await api.terminate("db1", "demo", "GLMABC")
    assert calls[-1][1] == "DELETE"
    before = len([entry for entry in calls if entry[1] != "GET"])
    value.freeform_tags = {}
    for operation in (
        api.action("db1", "demo", "start"),
        api.wallet("db1", "demo", "secret"),
        api.terminate("db1", "demo", "GLMABC"),
    ):
        with pytest.raises(CloudError, match="unowned"):
            await operation
    assert len([entry for entry in calls if entry[1] != "GET"]) == before
    value.freeform_tags = {"google-lm-slug": "demo"}
    api.settings.cloud_read_only = True
    with pytest.raises(CloudError, match="READ_ONLY"):
        await api.action("db1", "demo", "start")


def test_sdk_disables_credential_request_tracing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.cloud.settings import CloudSettings

    sdk = pytest.importorskip("oci")
    monkeypatch.setattr(
        sdk.config, "from_file", lambda *args: {"region": "us-ashburn-1", "log_requests": True}
    )
    observed = []

    def construct(config, **kwargs):
        observed.append(config["log_requests"])
        return object()

    monkeypatch.setattr(sdk.identity, "IdentityClient", construct)
    monkeypatch.setattr(sdk.database, "DatabaseClient", construct)
    client.OCIClient("test", CloudSettings(oci_config_file=tmp_path / "config"))
    assert observed == [False, False]
