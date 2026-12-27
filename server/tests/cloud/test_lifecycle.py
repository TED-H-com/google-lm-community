import json
import logging
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import tomlkit
from cloud_support import Harness, Sandbox, wallet_zip
from pydantic import SecretStr

from glm.api.app import create_app
from glm.api.routers import cloud as cloud_routes
from glm.cloud.files import PrivateFiles, password
from glm.cloud.models import PUBLIC_CLOUD_FAILURE, CloudConnection, CloudError
from glm.cloud.monitor import Autostart
from glm.cloud.service import database_name, request_shape
from glm.db import registry_file
from glm.db.cloud import next_due
from glm.db.registry import DatabaseConfig
from glm.store import jobs


@pytest.mark.parametrize(
    "stage",
    [
        "preflight",
        "credentials",
        "provision",
        "wallet",
        "register",
        "bootstrap",
        "initialize",
        "check",
    ],
)
async def test_resume_every_step(cloud: Harness, stage: str) -> None:
    def fail(message: str) -> None:
        if message.startswith(stage + ": done"):
            raise RuntimeError("injected failure; must not leak credentials")

    cloud.service.progress = fail
    with pytest.raises(CloudError, match=f"at {stage}.*Re-run"):
        await cloud.service.create("demo", "test", embedding="fake")
    cloud.service.progress = lambda message: None
    result = await cloud.service.create("demo", "test", embedding="fake")
    assert result["state"] == "ready"
    assert result["check"]["checks"]["oracle_text"]
    assert cloud.api.mutations == ["create", "wallet"]
    assert len(cloud.api.retry_tokens[0]) == 64
    assert cloud.api.requests[0]["admin_password"] == cloud.files.read_secret("admin_password")
    again = await cloud.service.create("demo", "test", title="新標題𠮷😀", embedding="fake")
    assert again["state"] == "ready"
    assert cloud.api.mutations == ["create", "wallet"]
    for directory in (cloud.files.wallet, cloud.files.secrets):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in directory.iterdir())
    assert sorted(p.name for p in cloud.files.wallet.iterdir()) == ["ewallet.pem", "tnsnames.ora"]


async def test_lost_create_response_and_exhausted_slot_resume(cloud: Harness) -> None:
    cloud.api.lost_create_response = True
    with pytest.raises(CloudError, match="provision"):
        await cloud.service.create("demo", "test", embedding="fake")
    saved = cloud.files.read_secret("admin_password")
    cloud.api.info.free_available = 0
    await cloud.service.create("demo", "test", embedding="fake")
    assert cloud.files.read_secret("admin_password") == saved
    assert cloud.api.mutations.count("create") == 1


@pytest.mark.parametrize("reason", ["slots", "region", "unknown", "collision", "registered"])
async def test_preflight_refuses_before_writes(cloud: Harness, reason: str) -> None:
    if reason == "slots":
        cloud.api.info.free_available = 0
    elif reason == "unknown":
        cloud.api.info.free_available = None
    elif reason == "region":
        cloud.api.info.eligible_26ai = False
        cloud.api.info.home_region = "unsupported-home-region"
    elif reason == "registered":
        registry_file.update(
            cloud.service.registry.settings.databases_file,
            "demo",
            cloud.raw_db.config,
            expected=None,
        )
    else:
        shape = request_shape(database_name("tenancy", "demo"), "unrelated", "tenancy")
        await cloud.api.create(shape, "test")
        cloud.api.databases["db1"].tags = {}
        cloud.api.mutations.clear()
    with pytest.raises(CloudError):
        await cloud.service.create("demo", "test", embedding="fake")
    assert not cloud.files.secrets.exists()
    assert cloud.api.mutations == []


async def test_dry_run_no_files_exact_shape(cloud: Harness) -> None:
    result = await cloud.service.create("demo", "test", dry_run=True)
    assert result["request"] == request_shape(database_name("tenancy", "demo"), "demo", "tenancy")
    assert not cloud.files.root.exists()
    assert not cloud.service.registry.settings.databases_file.exists()
    assert not cloud.api.mutations
    assert re.fullmatch(r"GLMDEMO[0-9A-F]{8}", result["request"]["db_name"])
    assert database_name("tenancy", "a-b") != database_name("tenancy", "ab")


async def test_autostart_preserves_existing_inline_password(cloud: Harness) -> None:
    path = cloud.service.registry.settings.databases_file
    inline = SecretStr("example" + "-only")
    document = tomlkit.parse(
        '# keep this comment\n[databases.demo]\ndsn="demo_tp"\nuser="GLMAPP"\n'
    )
    entry = document["databases"]["demo"]
    entry["password"] = inline.get_secret_value()
    entry["cloud"] = {
        "profile": "test",
        "region": "test",
        "database_id": "db1",
        "compartment_id": "root",
    }
    path.write_text(tomlkit.dumps(document))

    config = (await cloud.service.registry.entries())["demo"]
    cloud.service._autostart("demo", config, False)
    saved = (await cloud.service.registry.entries())["demo"]
    assert saved.cloud is not None and saved.cloud.autostart is False
    assert saved.password == inline
    cloud.service._autostart("demo", saved, None)
    restarted = (await cloud.service.registry.entries())["demo"]
    assert restarted.cloud is not None and restarted.cloud.autostart is None
    assert restarted.password == inline
    comment_preserved = "# keep this comment" in path.read_text()
    assert comment_preserved
    assert not cloud.api.mutations


@pytest.mark.parametrize("existing", [False, True])
async def test_registry_rejects_new_inline_password(cloud: Harness, existing: bool) -> None:
    path = cloud.service.registry.settings.databases_file
    current = None
    if existing:
        document = tomlkit.parse('[databases.demo]\ndsn="demo_tp"\nuser="GLMAPP"\n')
        document["databases"]["demo"]["password"] = "example" + "-old"
        path.write_text(tomlkit.dumps(document))
        current = (await cloud.service.registry.entries())["demo"]
    before = path.read_bytes() if path.exists() else None
    config = DatabaseConfig(
        dsn="demo_tp",
        user="GLMAPP",
        password=SecretStr("example" + "-new"),
        cloud=CloudConnection(
            profile="test", region="test", database_id="db1", compartment_id="root"
        ),
    )
    with pytest.raises(CloudError, match="must use credential files"):
        registry_file.update(path, "demo", config, expected=current)
    unchanged = (path.read_bytes() if path.exists() else None) == before
    assert unchanged


@pytest.mark.parametrize("destination", ["file", "environment"])
@pytest.mark.parametrize("wallet_source", ["environment", "file"])
async def test_registry_moves_inline_password_and_removes_cleared_fields(
    db: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    destination: str,
    wallet_source: str,
) -> None:
    secret = db.config.secret()
    document = tomlkit.parse(db.path.read_text())
    entry = document["databases"]["test"]
    entry.pop("password_env", None)
    entry.pop("password_file", None)
    entry["password"] = secret
    entry["wallet_dir"] = str(tmp_path / "old-wallet")
    entry["cloud"] = {
        "profile": "test",
        "region": "test",
        "database_id": "db1",
        "compartment_id": "root",
    }
    if wallet_source == "environment":
        entry["wallet_password_env"] = "GLM_TEST_OLD_WALLET_PASSWORD"
    else:
        entry["wallet_password_file"] = str(tmp_path / "old-wallet-password")
    db.path.write_text(tomlkit.dumps(document))
    current = (await db.registry.entries())["test"]
    file = tmp_path / "moved-secret"
    file.write_text(secret)
    monkeypatch.setenv("GLM_TEST_MOVED_PASSWORD", secret)
    updated = current.model_copy(
        update={
            "password": None,
            "password_file": str(file) if destination == "file" else None,
            "password_env": "GLM_TEST_MOVED_PASSWORD" if destination == "environment" else None,
            "wallet_dir": "",
            "wallet_password_env": "",
            "wallet_password_file": None,
            "cloud": None,
        }
    )
    registry_file.update(db.path, "test", updated, expected=current)
    keys = set(tomlkit.parse(db.path.read_text())["databases"]["test"])
    assert not (
        keys & {"password", "wallet_dir", "wallet_password_env", "wallet_password_file", "cloud"}
    )
    saved = (await db.registry.entries())["test"]
    assert saved == updated
    async with db.connection() as conn:
        with conn.cursor() as cursor:
            await cursor.execute("select 1 from dual")
            assert await cursor.fetchone() == (1,)


async def test_state_changes_wallet_and_ownership(cloud: Harness) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    assert (await cloud.service.change_state("demo", "stop")).lifecycle_state == "STOPPED"
    await cloud.service.change_state("demo", "stop")
    assert cloud.api.mutations.count("stop") == 1
    assert (await cloud.service.change_state("demo", "start")).lifecycle_state == "AVAILABLE"
    await cloud.service.wallet("demo")
    cloud.api.databases["db1"].tags = {}
    count = len(cloud.api.mutations)
    for operation in (cloud.service.change_state("demo", "stop"), cloud.service.wallet("demo")):
        with pytest.raises(CloudError, match="unowned"):
            await operation
    assert len(cloud.api.mutations) == count


async def test_missing_credentials_never_regenerated(cloud: Harness) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    (cloud.files.secrets / "admin_password").unlink()
    with pytest.raises(CloudError, match="Missing admin_password"):
        await cloud.service.create("demo", "test", embedding="fake")
    assert not (cloud.files.secrets / "admin_password").exists()


@pytest.mark.parametrize(
    "path", ["../../escape", "/absolute", "x/../../../escape", "..\\escape", "C:/escape"]
)
def test_wallet_traversal(tmp_path: Path, path: str) -> None:
    files = PrivateFiles(tmp_path, "test")
    with pytest.raises(CloudError, match="Unsafe"):
        files.install_wallet(wallet_zip(path))
    assert not files.wallet.exists()


def test_passwords_registry_and_secret_files(tmp_path: Path) -> None:
    for _ in range(300):
        value = password()
        assert 12 <= len(value) <= 30 and value.isascii() and value.isalnum()
        assert re.search("[A-Z]", value) and re.search("[a-z]", value) and re.search("[0-9]", value)
        assert "admin" not in value.lower()
    path = tmp_path / "registry.toml"
    before = '# keeper\n[databases.other] # comment\ndsn="x"\nuser="y"\npassword_env="TEST"\n'
    path.write_text(before)
    files = PrivateFiles(tmp_path, "test")
    files.ensure_secrets(existing_database=False)
    config = DatabaseConfig(
        dsn="test_tp",
        user="GLMAPP",
        password_file=str(files.secrets / "app_password"),
        wallet_dir=str(files.wallet),
        wallet_password_file=str(files.secrets / "wallet_password"),
    )
    registry_file.update(path, "test", config, expected=None)
    assert path.read_text().startswith(before)
    assert config.connect_args()["wallet_password"] == files.read_secret("wallet_password")
    assert files.read_secret("app_password") not in path.read_text()
    registry_file.update(path, "test", None, expected=config)
    assert path.read_text().rstrip() == before.rstrip()
    with pytest.raises(CloudError, match="concurrently"):
        registry_file.update(path, "test", config, expected=config)


async def test_autostart_due_rate_limit_and_failure(cloud: Harness) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    cloud.service.settings.cloud_autostart = True
    auto = Autostart(cloud.service.registry, cloud.service)
    cloud.api.databases["db1"].lifecycle_state = "STOPPED"
    auto.due["demo"] = datetime.now(UTC) + timedelta(hours=1)
    assert not await auto.maybe_start("demo")
    auto.due["demo"] = datetime.now(UTC) - timedelta(seconds=1)
    cloud.api.fail_start = True
    assert not await auto.maybe_start("demo")
    assert not await auto.maybe_start("demo")
    assert cloud.api.mutations.count("start") == 1
    auto.next_attempt["demo"] = 0
    cloud.api.fail_start = False
    assert await auto.maybe_start("demo")
    async with cloud.service.registry.connection("demo") as conn:
        await auto.observe("demo", conn)
    assert auto.due["demo"] is not None


async def test_autostart_refuses_database_that_is_not_always_free(
    cloud: Harness, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paid or unknown database must not start until a person explicitly allows it."""
    await cloud.service.create("demo", "test", embedding="fake")
    cloud.service.settings.cloud_autostart = True
    auto = Autostart(cloud.service.registry, cloud.service)
    database = cloud.api.databases["db1"]
    database.lifecycle_state = "STOPPED"
    database.is_free_tier = False
    auto.due["demo"] = datetime.now(UTC) - timedelta(seconds=1)
    caplog.set_level(logging.WARNING, logger="glm.cloud.monitor")
    polls = cloud.api.polls.get("db1", 0)
    started = await auto.maybe_start("demo")
    assert started is False, f"autostart reported success; mutations={cloud.api.mutations}"
    assert "start" not in cloud.api.mutations
    assert cloud.api.polls.get("db1", 0) == polls + 1
    assert any("not Always Free" in record.getMessage() for record in caplog.records)

    with pytest.raises(CloudError, match="not Always Free"):
        await cloud.service.change_state("demo", "start")
    assert "start" not in cloud.api.mutations
    assert (await cloud.service.change_state("demo", "start", allow_paid=True)).lifecycle_state == (
        "AVAILABLE"
    )
    assert cloud.api.mutations.count("start") == 1

    database.lifecycle_state = "STOPPED"
    database.is_free_tier = False
    cloud.service.registry.settings.auth_disabled = True
    monkeypatch.setattr(cloud_routes, "service", lambda request: cloud.service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=cloud.service.registry)),
        base_url="http://test",
    ) as http:
        refused = await http.post("/api/v1/notebooks/demo/cloud/start")
        assert refused.status_code == 409
        assert "not Always Free" in refused.text
        allowed = await http.post("/api/v1/notebooks/demo/cloud/start?allow_paid=true")
        assert allowed.status_code == 200, allowed.text
    assert cloud.api.mutations.count("start") == 2

    database.lifecycle_state = "STOPPED"
    database.is_free_tier = True
    auto.next_attempt["demo"] = 0
    auto.due["demo"] = datetime.now(UTC) - timedelta(seconds=1)
    caplog.clear()
    original_get = cloud.api.get

    async def unavailable(database_id: str):
        raise CloudError("provider did not answer")

    monkeypatch.setattr(cloud.api, "get", unavailable)
    assert await auto.maybe_start("demo") is False
    assert cloud.api.mutations.count("start") == 2
    assert any("unknown" in record.getMessage() for record in caplog.records)

    monkeypatch.setattr(cloud.api, "get", original_get)
    database.lifecycle_state = "STOPPED"
    database.is_free_tier = True
    auto.next_attempt["demo"] = 0
    auto.due["demo"] = datetime.now(UTC) - timedelta(seconds=1)
    caplog.clear()
    reads = {"n": 0}

    async def paid_on_the_start_read(database_id: str):
        reads["n"] += 1
        if reads["n"] >= 2:
            cloud.api.databases[database_id].is_free_tier = False
        return await original_get(database_id)

    monkeypatch.setattr(cloud.api, "get", paid_on_the_start_read)
    assert await auto.maybe_start("demo") is False
    assert cloud.api.mutations.count("start") == 2
    assert any("not Always Free" in record.getMessage() for record in caplog.records)


async def test_paid_start_problem_preserves_redaction(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    database = cloud.api.databases["db1"]
    database.lifecycle_state = "STOPPED"
    database.is_free_tier = False
    cloud.service.registry.settings.auth_disabled = True
    monkeypatch.setattr(cloud_routes, "service", lambda request: cloud.service)
    path = "/api/v1/notebooks/demo/cloud/start"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=cloud.service.registry)),
        base_url="http://test",
    ) as http:
        refused = await http.post(path)
        assert refused.status_code == 409
        assert refused.headers["content-type"] == "application/problem+json"
        assert refused.json() == {
            "type": "urn:google-lm:cloud:paid-start-refused",
            "title": "Cloud start failed",
            "status": 409,
            "detail": (
                "Database is not Always Free; pass --allow-paid or allow_paid=true to start it"
                " / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true"
            ),
            "code": "cloud_start_failed",
        }

        # A known password can coincide with part of the application's own sentence.
        monkeypatch.setattr(PrivateFiles, "known_passwords", lambda self: ["Always Free"])
        redacted = await http.post(path)
        assert redacted.status_code == 409
        assert redacted.json() == {
            **refused.json(),
            "detail": (
                "Database is not ***; pass --allow-paid or allow_paid=true to start it"
                " / 資料庫不屬於 ***；若要啟動，請加上 --allow-paid 或設定 allow_paid=true"
            ),
        }
    assert "start" not in cloud.api.mutations


async def test_provider_error_stays_in_cloud_route_logs(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    cloud.service.registry.settings.auth_disabled = True
    monkeypatch.setattr(cloud_routes, "service", lambda request: cloud.service)
    marker = "provider-diagnostic-rc2"

    async def fail(*args: object, **kwargs: object) -> None:
        # Provider text can look like the application's refusal.
        raise CloudError(f"Database is not Always Free; {marker}", code="cloud_sdk_missing")

    monkeypatch.setattr(cloud.service, "factory", fail)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=cloud.service.registry)),
        base_url="http://test",
    ) as http:
        for method, path, status, code in (
            ("POST", "/notebooks/demo/cloud/start", 409, "cloud_start_failed"),
            ("GET", "/cloud/profiles?profile=test", 503, "cloud_sdk_missing"),
            ("GET", "/cloud/databases?profile=test", 503, "cloud_sdk_missing"),
        ):
            caplog.clear()
            response = await http.request(method, "/api/v1" + path)
            assert response.status_code == status
            assert response.json()["code"] == code
            assert response.json()["type"] == "about:blank"
            assert response.json()["detail"] == PUBLIC_CLOUD_FAILURE
            assert marker not in response.text
            assert marker in caplog.text


async def test_due_query_uses_real_jobs(db: Sandbox) -> None:
    async with db.connection() as conn:
        before = await next_due(conn)
        job = await jobs.enqueue(conn, "noop", {})
        await conn.commit()
        assert await next_due(conn) == job.run_after
        assert before is not None and before > job.run_after


async def test_status_storage_dates_and_nulls(cloud: Harness) -> None:
    await cloud.service.create("demo", "test", embedding="fake")
    row = (await cloud.service.status("demo"))[0]
    assert row.storage_used_bytes and row.storage_used_bytes > 0
    assert row.notices == []
    value = cloud.api.databases["db1"]
    value.lifecycle_state = "STOPPED"
    value.stops_at = datetime.now(UTC) + timedelta(days=3)
    value.deletes_at = datetime.now(UTC) + timedelta(days=90)
    row = (await cloud.service.status("demo"))[0]
    text = json.dumps(row.model_dump(mode="json"))
    assert "Stops in 3 days" in text and "unless started" in text
    assert row.storage_used_bytes is None


async def test_worker_recovers_due_job_with_real_oracle(
    cloud: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.jobs.worker import Worker

    await cloud.service.create("demo", "test", embedding="fake")
    reg = cloud.service.registry
    async with reg.connection("demo") as conn:
        job = await jobs.enqueue(conn, "noop", {"cloud": "繁體中文𠮷😀"})
        await conn.commit()
    await reg.close()
    # A real failed Oracle login models transport unavailability until fake cloud starts.
    original = DatabaseConfig.connect_args

    def connect_args(config: DatabaseConfig) -> dict[str, object]:
        args = original(config)
        if config.cloud and cloud.api.databases["db1"].lifecycle_state == "STOPPED":
            args["password"] = "invalid-test-only"
        return args

    monkeypatch.setattr(DatabaseConfig, "connect_args", connect_args)
    cloud.api.databases["db1"].lifecycle_state = "STOPPED"
    cloud.service.settings.cloud_autostart = True
    worker = Worker(reg)
    worker._cloud_autostart = Autostart(reg, cloud.service)
    assert await worker.tick() == 1
    await worker.drain()
    async with reg.connection("demo") as conn:
        complete = await jobs.get(conn, job.id)
    assert complete and complete.state == "succeeded"
    assert cloud.api.mutations.count("start") == 1


def test_wallet_rejects_symlinks_and_public_secret_permissions(tmp_path: Path) -> None:
    import io
    import zipfile

    files = PrivateFiles(tmp_path, "test")
    data = io.BytesIO(wallet_zip())
    with zipfile.ZipFile(data, "a") as archive:
        entry = zipfile.ZipInfo("linked")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(entry, "../../outside")
    with pytest.raises(CloudError, match="Unsafe"):
        files.install_wallet(data.getvalue())
    files.ensure_secrets(existing_database=False)
    target = files.secrets / "admin_password"
    saved = target.read_text()
    target.chmod(0o644)
    with pytest.raises(CloudError, match="0600"):
        files.read_secret("admin_password")
    target.chmod(0o600)
    assert target.read_text() == saved


async def test_wait_timeout_is_resumable(cloud: Harness) -> None:
    cloud.service.settings.cloud_wait_timeout = 0.001
    with pytest.raises(CloudError, match="provision.*TimeoutError"):
        await cloud.service.create("demo", "test", embedding="fake")
    cloud.service.settings.cloud_wait_timeout = 30
    await cloud.service.create("demo", "test", embedding="fake")
    assert cloud.api.mutations.count("create") == 1
