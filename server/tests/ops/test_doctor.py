import asyncio
import json
import os
import re
import socket
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import oracledb
import pytest
import uvicorn
from conftest import Sandbox, admin_args
from pydantic import SecretStr

from glm.answer.prompt import SYSTEM
from glm.api.app import create_app
from glm.config import Settings
from glm.db import models
from glm.db.sql import error_code, execute, identifier, one, rows
from glm.embed import estimate_tokens
from glm.jobs.worker import Worker
from glm.ops.doctor import Doctor, Report, render
from glm.ops.settings import OpsSettings
from glm.ops.version import identity
from glm.store import ops


async def _sid(connection: oracledb.AsyncConnection) -> int:
    with connection.cursor() as cursor:
        await cursor.execute("select to_number(sys_context('userenv','sid')) from dual")
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def test_notebook_session_count(db: Sandbox) -> None:
    # The doctor counts every row of v$rsrc_session_info. The view has no user
    # predicate, and every harness notebook shares this database, so other tests
    # move the total. These three sessions are the ones this notebook opened. A sid
    # names one live session at a time but is reused after a session ends, so the
    # check is that each open session is a row, not that its sid was absent before.
    async with db.connection() as conn:
        async with AsyncExitStack() as stack:
            opened: list[int] = []
            for _ in range(3):
                extra = await stack.enter_async_context(
                    oracledb.connect_async(**db.config.connect_args())
                )
                opened.append(await _sid(extra))
            listed = {
                int(row["sid"]) for row in await rows(conn, "select sid from v$rsrc_session_info")
            }
            assert len(set(opened)) == 3
            assert set(opened) <= listed

    doctor = Doctor(Settings(databases_file=db.path), OpsSettings(session_limit=30))
    try:
        await doctor.database(db.slug, db.config, None, None)
        result = check(doctor.report, "database.sessions")
        used = result.metrics["used"]
        assert result.metrics["limit"] == 30
        assert result.status == ("warning" if used >= 30 * 0.8 else "ok")
        assert result.message == {
            "en": f"Database sessions: {used} / 30",
            "zh-Hant": f"資料庫連線數：{used}／30",
        }
    finally:
        await doctor.registry.close()


async def test_doctor_reports_duplicate_notebook_connections(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsn = db.config.dsn
    alternate = (
        dsn.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in dsn
        else dsn.replace("localhost", "127.0.0.1")
    )
    assert alternate != dsn
    db.path.write_text(
        db.path.read_text()
        + db.path.read_text()
        .replace("[databases.test]", "[databases.copy]")
        .replace(dsn, alternate)
    )
    await db.registry.close()
    doctor = Doctor(Settings(databases_file=db.path))

    async def skip(*args, **kwargs) -> None:
        pass

    monkeypatch.setattr(doctor, "service", skip)
    monkeypatch.setattr(doctor, "model_checks", skip)
    report = await doctor.run()
    duplicate = check(report, "database.duplicate", "copy")
    assert duplicate.status == "failure"
    assert "test" in duplicate.message["en"] and "test" in duplicate.message["zh-Hant"]


async def test_http_doctor_keeps_the_application_registry_open(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.registry.settings.auth_disabled = True
    pool = await db.registry.pool(db.slug)

    async def skip(*args, **kwargs) -> None:
        pass

    monkeypatch.setattr(Doctor, "service", skip)
    monkeypatch.setattr(Doctor, "model_checks", skip)
    app = create_app(registry=db.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/system/doctor")
    assert response.status_code == 200
    assert await db.registry.pool(db.slug) is pool
    async with db.connection() as conn:
        assert await ops.sessions(conn) >= 1


@pytest.fixture(autouse=True)
def isolated_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Discovery tests explicitly override this; other diagnostics must not run host CLIs.
    path = tmp_path / "ops-test-models.toml"
    path.write_text('[profiles.test]\nprovider="fake"\n[defaults]\nchat="test"\nfast="test"\n')
    path.chmod(0o600)
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))


def _normalize_check_id(check_id: str) -> str:
    if check_id.startswith("models.profile."):
        return "models.profile.<name>"
    if check_id.startswith("models.response."):
        return "models.response.<name>"
    return check_id


def check(report: Report, id: str, notebook: str | None = "test"):
    return next(c for c in report.checks if c.id == id and c.notebook == notebook)


@pytest.mark.parametrize("reason", [None, "The isolated page renderer requires libseccomp."])
async def test_doctor_uses_pages_status_probe(
    monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    calls = 0

    async def probe(self) -> str | None:
        nonlocal calls
        calls += 1
        return reason

    monkeypatch.setattr("glm.pages.renderer.Renderer.check", probe)
    doctor = Doctor()
    await doctor.service(False)
    assert calls == 1
    result = check(doctor.report, "service.page_renderer", None)
    assert result.status == ("failure" if reason else "ok")
    if reason:
        assert reason in result.message["en"]
        assert "libseccomp" in result.message["zh-Hant"]
        assert result.action and "Node 24" in result.action["en"]
        assert "Node 24" in result.action["zh-Hant"]


@pytest.mark.parametrize("missing", ["node24", "seccomp", "both", "bundle"])
async def test_doctor_page_renderer_fails_without_tools_in_both_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    import ctypes
    import shutil

    real_cdll = ctypes.CDLL
    if missing in {"node24", "both"}:
        old_node = tmp_path / "node-22"
        old_node.write_text(
            f"#!{sys.executable}\nimport subprocess,sys\n"
            f"raise SystemExit(subprocess.call([{shutil.which('node')!r}, '-e', "
            "\"Object.defineProperty(process.versions,'node',{value:'22.0.0'});\"+sys.argv[2]]))\n"
        )
        old_node.chmod(0o755)
        monkeypatch.setenv("GLM_PAGE_NODE", str(old_node))
    if missing in {"seccomp", "both"}:

        def no_seccomp(name: str, *args: object, **kwargs: object) -> object:
            if name == "libseccomp.so.2":
                raise OSError("libseccomp.so.2: cannot open shared object file")
            return real_cdll(name, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("glm.pages.renderer.ctypes.CDLL", no_seccomp)
    if missing == "bundle":
        monkeypatch.setenv("GLM_PAGE_RENDERER", str(tmp_path / "missing-renderer.mjs"))

    doctor = Doctor()
    await doctor.service(False)
    result = check(doctor.report, "service.page_renderer", None)
    assert result.status == "failure"
    assert result.action is not None
    assert "Node 24" in result.action["en"] and "libseccomp" in result.action["en"]
    assert "Node 24" in result.action["zh-Hant"] and "libseccomp" in result.action["zh-Hant"]
    if missing in {"node24", "both"}:
        assert "Node.js 24" in result.message["en"]
        assert "Node.js 24" in result.message["zh-Hant"]
    if missing in {"seccomp", "both"}:
        assert "libseccomp" in result.message["en"]
        assert "libseccomp" in result.message["zh-Hant"]
    if missing == "bundle":
        assert "make web" in result.message["en"]
        assert "make web" in result.message["zh-Hant"]


def _setup_healthy_files(db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path.chmod(0o700)
    db.path.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db.path))
    monkeypatch.setenv("GLM_OWNER_TOKEN", "healthy-owner-token-0123456789abcd")
    db.registry.settings.owner_token = SecretStr("healthy-owner-token-0123456789abcd")
    monkeypatch.setenv("GLM_SESSION_SECRET", "healthy-session-secret")
    file = tmp_path / "models.toml"
    file.write_text('[profiles.test]\nprovider="fake"\n[defaults]\nchat="test"\nfast="test"\n')
    file.chmod(0o600)
    monkeypatch.setenv("GLM_MODELS_FILE", str(file))
    monkeypatch.setenv("GLM_SESSION_LIMIT", "10000")  # Shared local Free container, not Autonomous.
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<title>test</title>")
    info = identity()
    info["built_at"] = "2026-11-10T00:00:00+00:00"
    info["web_built_at"] = "2026-11-10T00:00:00+00:00"
    info["web_commit"] = info["commit"]
    build_info = tmp_path / "build-info.json"
    build_info.write_text(json.dumps(info))
    monkeypatch.setenv("GLM_WEB_DIST", str(web))
    monkeypatch.setenv("GLM_BUILD_INFO_FILE", str(build_info))


@pytest.fixture
async def healthy(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Sandbox]:
    _setup_healthy_files(db, tmp_path, monkeypatch)
    worker = Worker(db.registry)
    await worker.tick()
    await worker.drain()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    monkeypatch.setenv("GLM_PORT", str(sock.getsockname()[1]))
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(db.registry.settings, db.registry),
            log_level="error",
            lifespan="off",
            proxy_headers=False,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        yield db
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        sock.close()


async def diagnose(db: Sandbox, **options) -> Report:
    settings = Settings(databases_file=db.path)
    return await Doctor(settings, OpsSettings(**options)).run()


@pytest.mark.onnx
async def test_healthy_doctor_and_models(healthy: Sandbox, tmp_path: Path) -> None:
    async with healthy.connection() as conn:
        conn.call_timeout = 60_000
        await models.load(conn, Path(os.environ["GLM_ONNX_MODEL_PATH"]))
    worker = Worker(healthy.registry)
    await worker.tick()
    await worker.drain()
    options = OpsSettings(doctor_check_seconds=10, doctor_total_seconds=60, doctor_model_seconds=30)
    report = await Doctor(Settings(databases_file=healthy.path), options).run(models=True)
    assert report.ok, report.model_dump_json(indent=2)
    assert all(c.status == "ok" for c in report.checks if c.id != "service.backup"), (
        report.model_dump_json(indent=2)
    )
    assert check(report, "database.schema").metrics["current"] >= 93
    assert check(report, "work.worker").metrics["age_seconds"] < 180
    assert check(report, "models.response.test", None).metrics["first_text_ms"] >= 0
    # Backup directory from service.env: missing archive warns, fresh archive is ok.
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    env_file = tmp_path / "service.env"
    env_file.write_text(f'GLM_BACKUP_DIR="{backups}"\n')
    env_file.chmod(0o600)
    warn_report = await Doctor(Settings(databases_file=healthy.path), options).run()
    assert check(warn_report, "service.backup", None).status == "warning"
    from glm.archive.backup import backup

    await backup(healthy.registry, [healthy.slug], backups)
    ok_report = await Doctor(Settings(databases_file=healthy.path), options).run()
    assert check(ok_report, "service.backup").status == "ok"
    from glm.ops.doctor import CHECK_REGISTRY

    known_ids = {spec.id for spec in CHECK_REGISTRY}
    missing_nb_report = await Doctor(Settings(databases_file=healthy.path), options).run(
        notebook="no-such-notebook"
    )
    cloud_db_file = tmp_path / "cloud-databases.toml"
    cloud_db_file.write_text(
        healthy.path.read_text() + f'\n[databases.{healthy.slug}.cloud]\nprofile = "DEFAULT"\n'
        'region = "us-ashburn-1"\n'
        'compartment_id = "ocid1.compartment.oc1..example"\n'
        'database_id = "ocid1.autonomousdatabase.oc1..example"\n'
    )
    cloud_db_file.chmod(0o600)
    inactivity_report = await Doctor(Settings(databases_file=cloud_db_file), options).run()
    deadline_report = await Doctor(
        Settings(databases_file=healthy.path),
        OpsSettings(doctor_total_seconds=0.0001),
    ).run()
    emitted_ids = {
        _normalize_check_id(chk.id)
        for rep in (report, ok_report, missing_nb_report, inactivity_report, deadline_report)
        for chk in rep.checks
    }
    assert emitted_ids <= known_ids, f"Unregistered doctor check IDs: {emitted_ids - known_ids}"
    assert known_ids <= emitted_ids, f"Registered checks never emitted: {known_ids - emitted_ids}"


@pytest.mark.parametrize(
    "fault", ["pending", "newer", "privilege", "model", "lease", "failed", "worker"]
)
async def test_individual_faults(healthy: Sandbox, fault: str) -> None:
    expected = {
        "pending": "database.schema",
        "newer": "database.schema",
        "privilege": "database.privileges",
        "model": "database.model_present",
        "lease": "work.expired",
        "failed": "work.failed",
        "worker": "work.worker",
    }
    statements = {
        "pending": "delete from schema_migrations where version=93",
        "newer": """insert into schema_migrations(version,name,checksum)
                    values(999,'999_future.sql',rpad('x',64,'x'))""",
        "model": "begin dbms_data_mining.drop_model('GLM_MULTILINGUAL_E5_SMALL'); end;",
        "lease": """insert into jobs(id,kind,state,lease_until)
                   values('01AAAAAAAAAAAAAAAAAAAAAAAA','future.kind','running',
                   systimestamp-interval '1' minute)""",
        "failed": """insert into jobs(id,kind,state,finished_at)
                    values('01BBBBBBBBBBBBBBBBBBBBBBBB','future.failed','failed',systimestamp)""",
        "worker": "update ops_worker set seen_at=null",
    }
    if fault == "privilege":
        async with oracledb.connect_async(**admin_args()) as conn:
            user = identifier(healthy.config.user)
            await execute(conn, f"grant create session to {user}")
            await execute(conn, f"revoke DB_DEVELOPER_ROLE, CTXAPP from {user}")
    elif fault != "model":
        async with healthy.connection() as conn:
            await execute(conn, statements[fault])
            await conn.commit()
    report = await diagnose(healthy)
    found = check(report, expected[fault])
    assert found.status != "ok", report.model_dump_json(indent=2)
    assert found.action and found.action["en"] and found.action["zh-Hant"]
    if fault == "model":
        for action in found.action.values():
            assert "glm db reembed <slug> --embedding oracle_onnx" in action
            assert 'glm db init <slug> --title "<title>"' in action
    if fault == "failed":
        assert found.message["en"] == "Jobs failed in the last 24 hours: 1"
        assert found.message["zh-Hant"] == "最近 24 小時失敗的工作數：1"
        assert found.metrics["count"] == {"future.failed": 1}
    if fault in {"pending", "newer"}:
        assert "[" not in found.message["en"]
        assert "[" not in found.message["zh-Hant"]


async def test_each_lifecycle_failure_shows_its_own_repair(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops import doctor as diagnostics

    keys = ("privileges", "vector_type", "oracle_text", "model_present", "job_handlers")
    original_check = diagnostics.lifecycle.check

    async def failing_checks(conn, settings, *, handler_kinds):
        result = await original_check(conn, settings, handler_kinds=handler_kinds)
        assert set(result.checks) == {*keys, "connectivity"}
        result.checks.update({key: False for key in keys})
        return result

    monkeypatch.setattr(diagnostics.lifecycle, "check", failing_checks)
    doctor = Doctor(
        Settings(databases_file=db.path),
        OpsSettings(doctor_check_seconds=10, doctor_total_seconds=60),
    )
    try:
        await doctor.database(db.slug, db.config, None, ())
        repairs = {spec.id: spec.fix for spec in diagnostics.CHECK_REGISTRY}
        for key in keys:
            result = check(doctor.report, f"database.{key}")
            assert result.status == "failure"
            assert result.action == repairs[result.id], key
    finally:
        await doctor.registry.close()


async def test_unresponsive_database_does_not_block_healthy(healthy: Sandbox) -> None:
    clients: list[asyncio.StreamWriter] = []

    def stalled(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        clients.append(writer)  # Accept TCP, never speak Oracle.

    listener = await asyncio.start_server(stalled, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    with healthy.path.open("a") as file:
        file.write(
            f'\n[databases.stalled]\ndsn="127.0.0.1:{port}/never"\n'
            'user="GLMT_DEAD"\npassword="do-not-print-this"\n'
        )
    started = time.monotonic()
    try:
        report = await diagnose(healthy, doctor_check_seconds=0.7, doctor_total_seconds=4)
        assert time.monotonic() - started < 5
        assert check(report, "database.connection").status == "ok"
        assert check(report, "database.connection", "stalled").status == "failure"
        assert "do-not-print-this" not in report.model_dump_json()
    finally:
        listener.close()
        for writer in clients:
            writer.close()
            await writer.wait_closed()
        await listener.wait_closed()


def _write_missing_model_profile() -> None:
    Path(os.environ["GLM_MODELS_FILE"]).write_text(
        '[profiles.missing]\nprovider="cli"\nrunner="agy"\n'
    )


async def test_config_faults_and_noninteractive_wallet(
    healthy: Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy.path.chmod(0o644)
    _write_missing_model_profile()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setenv("GLM_HOST", "0.0.0.0")
    monkeypatch.delenv("GLM_OWNER_TOKEN", raising=False)
    monkeypatch.setenv("GLM_AUTH_DISABLED", "true")
    report = await diagnose(healthy)
    for id in [
        "config.databases",
        "models.profile.missing",
        "service.authentication",
        "service.public_url",
    ]:
        assert check(report, id, None).status == "failure"
    # Malformed/encrypted PEM with no configured password must fail without a TTY.
    wallet = tmp_path / "wallet"
    wallet.mkdir(mode=0o700)
    (wallet / "tnsnames.ora").write_text("not-a-fixture-private-value-4821")
    (wallet / "ewallet.pem").write_text(
        "-----BEGIN ENCRYPTED PRIVATE KEY-----\nfixture-private-value-4821\n"
    )
    # Private files, so the check reaches the PEM itself rather than stopping at permissions.
    (wallet / "tnsnames.ora").chmod(0o600)
    (wallet / "ewallet.pem").chmod(0o600)
    with healthy.path.open("a") as file:
        file.write(
            f'\n[databases.wallet]\ndsn="alias"\nuser="GLMT_WALLET"\npassword="fixture-private-value-4821"\n'
            f'wallet_dir="{wallet}"\n'
        )
    proc = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("glm")),
        "doctor",
        "--json",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), 15)
    assert proc.returncode == 1
    result = Report.model_validate_json(stdout)
    assert check(result, "config.credentials", "wallet").status == "failure"
    assert b"fixture-private-value-4821" not in stdout and b"Enter PEM" not in stderr


async def test_credential_file_readable_by_others_is_named(
    healthy: Sandbox, tmp_path: Path
) -> None:
    secret = tmp_path / "leaky-password"
    secret.write_text("secret")
    secret.chmod(0o644)
    with healthy.path.open("a") as file:
        file.write(
            f'\n[databases.leaky]\ndsn="alias"\nuser="GLMT_LEAKY"\npassword_file="{secret}"\n'
        )
    leaky = check(await diagnose(healthy), "config.credentials", "leaky")
    assert leaky.status == "failure"
    assert str(secret) in leaky.message["en"] and str(secret) in leaky.message["zh-Hant"]
    assert leaky.action and "chmod 600" in leaky.action["en"]
    secret.chmod(0o600)
    private = check(await diagnose(healthy), "config.credentials", "leaky")
    assert str(secret) not in private.message["en"]


async def test_owner_endpoint(healthy: Sandbox) -> None:
    settings = Settings(
        databases_file=healthy.path,
        owner_token=SecretStr("private-owner"),
        auth_disabled=False,
    )
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        for path in ("/health", "/api/v1/health"):
            res = await client.get(path)
            assert res.status_code == 200
            assert res.json() == {"status": "ok"}
        static_probe = await client.get("/build-info.json")
        assert "commit" not in static_probe.text and "built_at" not in static_probe.text

        for path in (
            "/api/v1/system/doctor",
            "/api/v1/system/doctor?notebook=test",
            "/api/v1/system/doctor?notebook=no-such-notebook",
        ):
            for headers in ({}, {"Authorization": "Bearer bogus-token"}):
                unauth = await client.get(path, headers=headers)
                assert unauth.status_code == 401
                assert unauth.json()["code"] == "unauthorized"
                assert "commit" not in unauth.text

        response = await client.get(
            "/api/v1/system/doctor", headers={"Authorization": "Bearer private-owner"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["checks"]
        assert body["version"]["commit"] != "unknown"
        assert "private-owner" not in response.text
    await app.state.registry.close()


async def test_fresh_installation_doctor_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# No databases configured yet\n")
    db_file.chmod(0o600)
    (cfg / "models.toml.example").write_text("# Example models\n")
    (cfg / "models.toml.example").chmod(0o600)

    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_MODELS_FILE", str(cfg / "models.toml"))
    monkeypatch.delenv("GLM_ONNX_MODEL_PATH", raising=False)
    monkeypatch.setenv("GLM_MODEL_CACHE", str(tmp_path / "empty-model-cache"))
    for key in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(
        "glm.llm.cli.binary",
        lambda runner: "/usr/bin/claude" if runner == "claude" else None,
    )

    async def _fake_avail(runner: str) -> tuple[bool, str | None]:
        return (True, None) if runner == "claude" else (False, "not installed")

    monkeypatch.setattr("glm.llm.cli.availability", _fake_avail)

    report = await Doctor().run()
    assert check(report, "config.models", None).status == "ok"
    models_cfg = check(report, "models.config", None)
    assert models_cfg.status == "ok"
    assert "claude" in models_cfg.message["en"]
    assert check(report, "service.embedding_file", None).status == "ok"
    reg_chk = check(report, "config.registry", None)
    assert reg_chk.status == "warning"
    assert reg_chk.action is not None
    assert "glm cloud create" in reg_chk.action["en"]
    assert "glm db bootstrap" in reg_chk.action["en"]
    assert "glm db init" in reg_chk.action["en"]
    for action in reg_chk.action.values():
        assert "<slug>" in action and "<profile>" in action and '"<title>"' in action
        assert "SLUG" not in action and "PROFILE" not in action
    backup_action = check(report, "service.backup", None).action
    assert backup_action is not None
    for action in backup_action.values():
        assert "glm service install --backup-dir <dir>" in action

    # When no CLI runner is signed in and no models.toml exists, models.config fails
    # with sign-in instructions.
    monkeypatch.setattr("glm.llm.cli.binary", lambda runner: None)
    report_no_runner = await Doctor().run()
    assert check(report_no_runner, "config.models", None).status == "ok"
    no_runner_cfg = check(report_no_runner, "models.config", None)
    assert no_runner_cfg.status == "failure"
    assert no_runner_cfg.action is not None
    assert "claude" in no_runner_cfg.action["en"]


def test_doctor_registry_matches_install_guides() -> None:
    from glm.ops import doctor

    assert hasattr(doctor, "CHECK_REGISTRY"), "doctor module must define CHECK_REGISTRY"
    assert hasattr(doctor, "render_check_table"), "doctor module must define render_check_table"

    repo_root = Path(__file__).resolve().parents[3]
    en_guide = (repo_root / "docs/INSTALL.md").read_text()
    zh_guide = (repo_root / "docs/INSTALL.zh-TW.md").read_text()

    en_table = doctor.render_check_table("en")
    zh_table = doctor.render_check_table("zh-Hant")

    assert en_table in en_guide, (
        "docs/INSTALL.md troubleshooting table is out of sync with CHECK_REGISTRY"
    )
    assert zh_table in zh_guide, (
        "docs/INSTALL.zh-TW.md troubleshooting table is out of sync with CHECK_REGISTRY"
    )

    known_ids = {spec.id for spec in doctor.CHECK_REGISTRY}
    assert len(known_ids) == len(doctor.CHECK_REGISTRY), "Duplicate IDs in CHECK_REGISTRY"
    assert "service.archive" not in known_ids
    specs = {spec.id: spec for spec in doctor.CHECK_REGISTRY}
    for language in ("en", "zh-Hant"):
        registry_fix = specs["config.registry"].fix[language]
        assert "<slug>" in registry_fix and "<profile>" in registry_fix
        assert '"<title>"' in registry_fix
        assert "glm db " not in specs["database.oracle_text"].fix[language]
        assert (
            "glm db reembed <slug> --embedding oracle_onnx"
            in (specs["database.model_present"].fix[language])
        )
        assert (
            'glm db init <slug> --title "<title>"' in specs["database.model_present"].fix[language]
        )


@pytest.mark.parametrize("raw", ["", "   \t\n  "])
async def test_doctor_treats_an_empty_owner_token_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty registry\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_HOST", "0.0.0.0")
    monkeypatch.setenv("GLM_AUTH_DISABLED", "false")
    monkeypatch.setenv("GLM_OWNER_TOKEN", raw)
    seen: list[tuple[str, dict[object, object]]] = []
    commit = identity()["commit"]

    class Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def get(self, url: str, headers: object = None):
            seen.append((url, dict(headers or {})))  # type: ignore[arg-type]

            class Response:
                def raise_for_status(self) -> None:
                    return None

                def json(self) -> dict[str, object]:
                    if url.endswith("/health"):
                        return {"status": "ok"}
                    return {"version": {"commit": commit}}

            return Response()

    monkeypatch.setattr("glm.ops.doctor.httpx.AsyncClient", Client)
    report = await Doctor().run()
    assert check(report, "service.authentication", None).status == "failure"
    assert check(report, "service.owner_token_length", None).status == "ok"
    authorization = [
        headers.get("Authorization") or headers.get(b"authorization")
        for url, headers in seen
        if url.endswith("/api/v1/system/doctor")
    ]
    assert authorization == [None]


async def test_doctor_warns_for_a_short_owner_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty registry\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_OWNER_TOKEN", "  short  ")
    short = check(await Doctor().run(), "service.owner_token_length", None)
    assert short.status == "warning"
    assert short.action and short.action["en"] and short.action["zh-Hant"]

    monkeypatch.setenv("GLM_OWNER_TOKEN", "")
    empty = check(await Doctor().run(), "service.owner_token_length", None)
    assert empty.status == "ok"

    monkeypatch.setenv("GLM_OWNER_TOKEN", "  " + "x" * 32 + "  ")
    long = check(await Doctor().run(), "service.owner_token_length", None)
    assert long.status == "ok"


async def test_doctor_reports_session_secret_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty registry\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.delenv("GLM_SESSION_SECRET", raising=False)

    ephemeral = check(await Doctor().run(), "service.session_secret", None)
    assert ephemeral.status == "warning"
    assert "restart" in ephemeral.message["en"]
    assert "重新啟動" in ephemeral.message["zh-Hant"]

    monkeypatch.setenv("GLM_SESSION_SECRET", "independent-test-secret")
    configured = check(await Doctor().run(), "service.session_secret", None)
    assert configured.status == "ok"


async def test_proxy_and_auth_doctor_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_HOST", "127.0.0.1")
    monkeypatch.setenv("GLM_PUBLIC_URL", "https://notebooks.example.com")
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "")
    monkeypatch.setenv("GLM_AUTH_DISABLED", "true")
    monkeypatch.setenv("GLM_OWNER_TOKEN", "owner-token-123")

    report = await Doctor().run()
    # 5a: https public URL with empty GLM_TRUSTED_PROXIES must fail service.trusted_proxies
    # naming the line to add.
    tp = check(report, "service.trusted_proxies", None)
    assert tp.status == "failure"
    assert tp.action is not None
    assert "GLM_TRUSTED_PROXIES=" in tp.action["en"]

    # 5b: GLM_AUTH_DISABLED=true with GLM_PUBLIC_URL set must fail service.authentication
    # even on loopback.
    auth = check(report, "service.authentication", None)
    assert auth.status == "failure"

    # Once GLM_TRUSTED_PROXIES="127.0.0.1" and GLM_AUTH_DISABLED="false", both pass.
    monkeypatch.setenv("GLM_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("GLM_AUTH_DISABLED", "false")
    report_ok = await Doctor().run()
    assert check(report_ok, "service.trusted_proxies", None).status == "ok"
    assert check(report_ok, "service.authentication", None).status == "ok"


async def test_cloud_database_unreachable_reports_stopped_state_and_start_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text(
        "[databases.cloudnb]\n"
        'user = "u"\n'
        'password = "p"\n'
        'dsn = "127.0.0.1:1/FREEPDB1"\n'
        "[databases.cloudnb.cloud]\n"
        'profile = "DEFAULT"\n'
        'region = "us-ashburn-1"\n'
        'compartment_id = "ocid1.compartment.oc1..example"\n'
        'database_id = "ocid1.autonomousdatabase.oc1..example"\n\n'
        "[databases.localnb]\n"
        'user = "u"\n'
        'password = "p"\n'
        'dsn = "127.0.0.1:1/FREEPDB1"\n'
    )
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_DOCTOR_CHECK_SECONDS", "0.5")

    report = await Doctor().run()
    cloud_conn = check(report, "database.connection", "cloudnb")
    assert cloud_conn.status == "failure"
    assert "stop" in cloud_conn.message["en"].lower()
    assert "停止" in cloud_conn.message["zh-Hant"]
    assert cloud_conn.action is not None
    assert "glm cloud start cloudnb" in cloud_conn.action["en"]
    assert "glm cloud start cloudnb" in cloud_conn.action["zh-Hant"]

    local_conn = check(report, "database.connection", "localnb")
    assert local_conn.status == "failure"
    assert local_conn.action is not None
    assert "glm cloud start" not in local_conn.action["en"]


async def test_doctor_runs_are_serialised_and_shared_in_process(
    healthy: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db import lifecycle

    orig_keepalive = lifecycle.keepalive
    calls = 0

    async def slow_keepalive(conn) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.15)
        await orig_keepalive(conn)

    monkeypatch.setattr("glm.ops.doctor.lifecycle.keepalive", slow_keepalive)

    settings = Settings(databases_file=healthy.path)
    r1, r2 = await asyncio.gather(
        Doctor(settings).run(),
        Doctor(settings).run(),
    )
    assert check(r1, "database.connection").status == "ok"
    assert check(r2, "database.connection").status == "ok"
    assert calls == 1


def test_doctor_report_fits_eighty_display_columns() -> None:
    import unicodedata

    from glm.ops.doctor import Check, render

    def cells(text: str) -> int:
        return sum(
            0
            if unicodedata.combining(c) or unicodedata.category(c) == "Cf"
            else 2
            if unicodedata.east_asian_width(c) in {"W", "F"}
            else 1
            for c in text
        )

    report = Report(
        version={},
        checks=[
            Check(
                id="database.connection",
                notebook="a-long-notebook-name-" * 4,
                status="failure",
                message={
                    "en": "A stopped notebook needs to be started before retrying. " * 4,
                    "zh-Hant": "無法連線至筆記本資料庫，請啟動後再試。😀𠮷" * 4,
                },
                action={
                    "en": "Run glm cloud start a-long-notebook-name and repeat glm doctor.",
                    "zh-Hant": "請執行 glm cloud start a-long-notebook-name 啟動筆記本資料庫。",
                },
            )
        ],
    )
    widths = {}
    for language in ("en", "zh-Hant"):
        output = render(report, language)
        widths[language] = max(map(cells, output.splitlines()))
        assert "failure" in output.lower()
        if language == "zh-Hant":
            assert "😀𠮷" in output
    print(f"doctor_report_max_columns={widths}")
    assert all(width <= 80 for width in widths.values()), widths


async def test_ten_notebooks_are_parallel_and_leave_no_sessions(healthy: Sandbox) -> None:
    from glm.db.sql import one

    clients: list[asyncio.StreamWriter] = []

    def stalled(reader, writer):
        clients.append(writer)

    listener = await asyncio.start_server(stalled, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    with healthy.path.open("a") as file:
        for index in range(9):
            file.write(
                f'\n[databases.stopped{index}]\ndsn="127.0.0.1:{port}/stopped"\nuser="unused"\npassword="unused"\n'
            )
    async with oracledb.connect_async(**admin_args()) as admin:

        async def count_sessions():
            row = await one(
                admin,
                "select count(*) n from v$session where username=:user_name",
                {"user_name": healthy.config.user},
            )
            assert row
            return row["n"]

        before = await count_sessions()
        doctor = Doctor(
            Settings(databases_file=healthy.path),
            OpsSettings(doctor_check_seconds=1, doctor_total_seconds=6),
        )
        started = time.monotonic()
        try:
            report = await doctor.run()
            elapsed = time.monotonic() - started
            after = await count_sessions()
            print(
                f"ten_notebooks_seconds={elapsed:.3f} "
                f"sessions_before={before} sessions_after={after}"
            )
            assert elapsed < 7
            assert clients  # The nine aliases now share one pool and connection budget.
            assert check(report, "database.connection").status == "ok"
            assert all(
                check(report, "database.connection", f"stopped{i}").status == "failure"
                for i in range(9)
            )
            assert after <= before  # Shared admission may close an idle application session.
            assert not doctor.registry._pools and not doctor.registry._closing
        finally:
            listener.close()
            for writer in clients:
                writer.close()
                await writer.wait_closed()
            await listener.wait_closed()
            await doctor.registry.close()


async def test_abandoned_doctor_run_closes_sessions_and_releases_shared_result(
    healthy: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops import doctor as diagnostics

    started = asyncio.Event()
    finish = asyncio.Event()
    original = diagnostics.lifecycle.keepalive

    async def pause(conn):
        await original(conn)
        started.set()
        await finish.wait()

    monkeypatch.setattr(diagnostics.lifecycle, "keepalive", pause)
    doctor = Doctor(Settings(databases_file=healthy.path))
    caller = asyncio.create_task(doctor.run())
    await asyncio.wait_for(started.wait(), 5)
    running = next(iter(diagnostics._inflight_runs.values()))
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    finish.set()
    await asyncio.wait_for(running, 15)
    assert not doctor.registry._pools and not doctor.registry._closing
    assert not diagnostics._inflight_runs


async def test_deadline_before_tasks_reports_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty\n")
    db_file.chmod(0o600)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))

    doctor = Doctor(
        Settings(databases_file=db_file),
        OpsSettings(config_dir=cfg, doctor_total_seconds=0.01),
    )

    async def slow_entries():
        await asyncio.Future()
        return {}

    monkeypatch.setattr(doctor.registry, "entries", slow_entries)
    report = await doctor.run()
    assert not report.ok
    deadline = check(report, "deadline", None)
    assert deadline.status == "failure"
    assert "total diagnostic deadline reached" in deadline.message["en"]
    assert "已達診斷總時間上限" in deadline.message["zh-Hant"]
    assert deadline.action and deadline.action["en"] and deadline.action["zh-Hant"]


async def test_migration_discovery_runs_once_off_event_loop_before_checks(
    healthy: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from glm.db import migrations

    healthy.path.write_text(
        healthy.path.read_text()
        + "\n"
        + healthy.path.read_text().replace("[databases.test]", "[databases.second]")
    )
    loop_thread = threading.current_thread()
    original_discover = migrations.discover
    original_bounded = Doctor.bounded
    bounded_started = False
    discover_calls: list[tuple[bool, bool]] = []

    def tracked_discover(directory: Path | None = None):
        discover_calls.append((threading.current_thread() is not loop_thread, not bounded_started))
        return original_discover(directory)

    async def tracked_bounded(self: Doctor, id: str, nb: str | None, operation):
        nonlocal bounded_started
        if nb is not None:
            bounded_started = True
        await original_bounded(self, id, nb, operation)

    monkeypatch.setattr(migrations, "discover", tracked_discover)
    monkeypatch.setattr(Doctor, "bounded", tracked_bounded)

    report = await diagnose(healthy)
    assert check(report, "database.schema", "test").status == "ok"
    assert check(report, "database.schema", "second").status == "ok"
    assert discover_calls == [(True, True)]


async def test_migration_discovery_failure_returns_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.db import migrations
    from glm.ops.doctor import render

    db_file = tmp_path / "databases.toml"
    db_file.write_text("# Empty\n")
    doctor = Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=tmp_path))

    def broken_discovery():
        raise ValueError("Duplicate migration version")

    monkeypatch.setattr(migrations, "discover", broken_discovery)
    report = await doctor.run()
    assert not report.ok
    assert check(report, "database.schema", None).status == "failure"
    assert check(report, "config.registry", None).status == "warning"
    assert Report.model_validate_json(report.model_dump_json()) == report
    assert "FAILURE" in render(report)
    assert "FAILURE" in render(report, "zh-Hant")


async def test_handler_discovery_runs_once_off_loop_before_checks(
    healthy: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from glm.ops import doctor as diagnostics

    healthy.path.write_text(
        healthy.path.read_text()
        + "\n"
        + healthy.path.read_text().replace("[databases.test]", "[databases.second]")
    )
    loop_thread = threading.current_thread()
    original_discover = diagnostics.discover
    original_bounded = Doctor.bounded
    bounded_started = False
    calls = []

    def tracked_discover():
        calls.append((threading.current_thread() is not loop_thread, not bounded_started))
        return original_discover()

    async def tracked_bounded(self, id, nb, operation):
        nonlocal bounded_started
        if nb is not None:
            bounded_started = True
        await original_bounded(self, id, nb, operation)

    monkeypatch.setattr(diagnostics, "discover", tracked_discover)
    monkeypatch.setattr(Doctor, "bounded", tracked_bounded)
    report = await diagnose(healthy)
    assert check(report, "database.privileges", "test").status == "ok"
    assert check(report, "database.privileges", "second").status == "ok"
    assert calls == [(True, True)]


@pytest.mark.parametrize("phase", ["registry", "migrations", "checks"])
async def test_total_deadline_preserves_completed_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    import threading

    from glm.db import migrations
    from glm.ops.doctor import render

    db_file = tmp_path / "databases.toml"
    db_file.write_text("# Empty\n")
    doctor = Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=tmp_path))
    loop = asyncio.get_running_loop()
    deadline = asyncio.Timeout(None)
    reached = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    original_timeout = asyncio.timeout

    def timeout(seconds):
        return (
            deadline
            if seconds == doctor.options.doctor_total_seconds
            else original_timeout(seconds)
        )

    async def entries():
        if phase == "registry":
            reached.set()
            await asyncio.Future()
        return {}

    def discovery():
        if phase == "migrations":
            loop.call_soon_threadsafe(reached.set)
            try:
                assert release.wait(15), "Test must release discovery thread"
            finally:
                loop.call_soon_threadsafe(finished.set)
        return []

    async def service(*args):
        doctor.add("service.api", "ok", "Completed", "已完成")

    async def model_checks(*args):
        if phase == "checks":
            reached.set()
            await asyncio.Future()

    monkeypatch.setattr(asyncio, "timeout", timeout)
    monkeypatch.setattr(doctor.registry, "entries", entries)
    monkeypatch.setattr(migrations, "discover", discovery)
    monkeypatch.setattr(doctor, "service", service)
    monkeypatch.setattr(doctor, "model_checks", model_checks)
    running = asyncio.create_task(doctor.run())
    try:
        await asyncio.wait_for(reached.wait(), 10)
        deadline.reschedule(loop.time())
        report = await asyncio.wait_for(running, 5)
        assert not report.ok
        assert check(report, "deadline", None).status == "failure"
        assert check(report, "config.databases", None)
        if phase == "checks":
            assert check(report, "service.api", None).status == "ok"
        snapshot = report.model_dump_json()
        assert Report.model_validate_json(snapshot) == report
        assert "FAILURE" in render(report)
        assert "FAILURE" in render(report, "zh-Hant")
    finally:
        release.set()
        if phase == "migrations":
            await asyncio.wait_for(finished.wait(), 5)
        await asyncio.wait_for(running, 5)
    assert report.model_dump_json() == snapshot


async def test_doctor_warns_when_installed_unit_differs_from_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.service import Installation

    fake_home = tmp_path / "home"
    cfg = fake_home / ".config/google-lm"
    unit_dir = fake_home / ".config/systemd/user"
    cfg.mkdir(parents=True, mode=0o700)
    db_file = cfg / "databases.toml"
    db_file.write_text("# Empty\n")
    db_file.chmod(0o600)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")

    install_path = "/opt/bin:/usr/bin:/bin"
    monkeypatch.setenv("PATH", install_path)
    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg)
    rendered = inst.render()
    inst.write(rendered, {"GLM_HOST": "127.0.0.1", "GLM_PORT": "18520"})

    # Both a login shell and the API started from the unit must agree with the installer.
    service_path = f"{fake_home}/.local/bin:{fake_home}/.npm-global/bin:{install_path}"
    for path in ("/usr/bin:/bin", service_path):
        monkeypatch.setenv("PATH", path)
        ok_report = await Doctor(
            Settings(databases_file=db_file), OpsSettings(config_dir=cfg)
        ).run()
        ok_chk = check(ok_report, "service.units", None)
        assert ok_chk.status == "ok"
        assert ok_chk.action is None

    # 2. Outdated unit -> warning with fix glm service refresh
    (unit_dir / "google-lm.service").write_text(
        rendered["google-lm.service"] + '\nEnvironmentFile="/old/service.env"\n'
    )
    warn_report = await Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=cfg)).run()
    warn_chk = check(warn_report, "service.units", None)
    assert warn_chk.status == "warning"
    assert "google-lm.service" in warn_chk.message["en"]
    assert "google-lm.service" in warn_chk.message["zh-Hant"]
    assert warn_chk.action is not None
    assert "glm service refresh" in warn_chk.action["en"]
    assert "glm service refresh" in warn_chk.action["zh-Hant"]

    # 3. After refresh, doctor reports ok again
    assert inst.refresh() == ["google-lm.service"]
    fixed_report = await Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=cfg)).run()
    assert check(fixed_report, "service.units", None).status == "ok"

    (unit_dir / "google-lm.service").write_text(
        rendered["google-lm.service"].replace("PATH=", "PATH=/private-%h:")
    )
    report = await Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=cfg)).run()
    problem = check(report, "service.units", None)
    assert problem.status == "warning"
    assert problem.action and "--reset-path" in problem.action["en"]
    assert "private-" not in problem.model_dump_json()

    backup = tmp_path / "backup"
    monkeypatch.setenv("PATH", install_path)
    inst.write(inst.render(backup_dir=backup), {"GLM_BACKUP_DIR": str(backup)})
    # A consistent, valid edit is the complete installed value, even without home prefixes.
    custom_path = "/custom/bin:/usr/bin"
    for unit in unit_dir.glob("*.service"):
        assert service_path in unit.read_text()
        unit.write_text(unit.read_text().replace(service_path, custom_path))
    monkeypatch.setenv("PATH", "/different")
    report = await Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=cfg)).run()
    assert check(report, "service.units", None).status == "ok"
    assert inst.refresh() == []
    assert set(inst.refresh(reset_path=True)) == {"google-lm.service", "google-lm-backup.service"}
    assert all(custom_path not in unit.read_text() for unit in unit_dir.glob("*.service"))

    with inst.env_file.open("a") as env:
        env.write("GLM_BACKUP_KEEP=private-invalid-count\n")
    report = await Doctor(Settings(databases_file=db_file), OpsSettings(config_dir=cfg)).run()
    problem = check(report, "service.units", None)
    assert problem.status == "warning"
    assert "GLM_BACKUP_KEEP" in problem.message["en"]
    assert "private-invalid-count" not in report.model_dump_json()


async def test_doctor_lists_channel_bindings_with_unconfigured_accounts(
    healthy: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.store import channels as channel_store

    channels_file = tmp_path / "channels.toml"
    channels_file.write_text(
        '[accounts.configured_bot]\nchannel = "telegram"\nmode = "polling"\ntoken = "tok"\n'
    )
    channels_file.chmod(0o600)
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(channels_file))

    async with healthy.connection() as conn:
        await channel_store.bind(
            conn, "configured_bot", "telegram", "chat-ok", "Configured Chat", "reader"
        )
        missing_binding = await channel_store.bind(
            conn, "missing_bot", "telegram", "chat-missing", "Moved Chat", "reader"
        )
        await conn.commit()

    report = await diagnose(healthy)
    chk = check(report, "channels.bindings")
    assert chk.status == "warning"
    assert "missing_bot" in chk.message["en"] and "chat-missing" in chk.message["en"]
    assert "missing_bot" in chk.message["zh-Hant"] and "chat-missing" in chk.message["zh-Hant"]
    assert "configured_bot" not in chk.message["en"]
    assert chk.metrics["unconfigured"] == [
        {
            "id": missing_binding.id,
            "account": "missing_bot",
            "channel": "telegram",
            "chat_id": "chat-missing",
            "chat_title": "Moved Chat",
        }
    ]
    assert chk.action is not None

    channels_file.write_text(
        '[accounts.configured_bot]\nchannel = "telegram"\nmode = "polling"\ntoken = "tok"\n'
        '[accounts.missing_bot]\nchannel = "telegram"\nmode = "polling"\ntoken = "tok2"\n'
    )
    report_ok = await diagnose(healthy)
    ok_chk = check(report_ok, "channels.bindings")
    assert ok_chk.status == "ok"
    assert ok_chk.metrics["unconfigured"] == []
    _assert_channel_state_docs()


async def test_doctor_uses_only_service_channel_accounts(
    healthy: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.store import channels as channel_store

    # The process-wide log redactor remembers these tokens. Keep notebook slugs visible.
    service_file = tmp_path / "service-channels.toml"
    service_file.write_text(
        '[accounts.configured_bot]\nchannel = "telegram"\ntoken = "doctor-fixture-token"\n'
        '[accounts.wrong_channel]\nchannel = "discord"\ntoken = "doctor-fixture-token"\n'
    )
    config_dir = tmp_path / "doctor-config"
    config_dir.mkdir(mode=0o700)
    (config_dir / "channels.toml").write_text(
        '[accounts.missing_bot]\nchannel = "telegram"\ntoken = "doctor-fixture-token"\n'
    )
    monkeypatch.setenv("GLM_CHANNELS_FILE", str(service_file))

    async with healthy.connection() as conn:
        await channel_store.bind(conn, "configured_bot", "telegram", "chat-ok")
        missing = await channel_store.bind(
            conn, "missing_bot", "telegram", "chat-missing", "Moved Chat"
        )
        await channel_store.bind(conn, "wrong_channel", "telegram", "chat-other")
        revoked = await channel_store.bind(conn, "revoked_bot", "telegram", "chat-revoked")
        await channel_store.unbind(conn, revoked.id)
        await conn.commit()

    report = await diagnose(healthy, config_dir=config_dir)
    result = check(report, "channels.bindings")
    assert result.status == "warning"
    assert result.metrics["active"] == 3
    assert result.metrics["unconfigured"] == [
        {
            "id": missing.id,
            "account": "missing_bot",
            "channel": "telegram",
            "chat_id": "chat-missing",
            "chat_title": "Moved Chat",
        }
    ]
    for language in ("en", "zh-Hant"):
        output = render(report, language)
        assert "missing_bot" in output and "chat-missing" in output
        assert "wrong_channel" not in output and "revoked_bot" not in output


def _assert_channel_state_docs() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    agents_md = (repo_root / "AGENTS.md").read_text()
    assert (
        "The application's only out-of-database state is its configuration under "
        "`~/.config/google-lm/`: the bootstrap file that lists database connections "
        "and their secrets, the model providers, the channel accounts and the service "
        "environment. It holds no content of any notebook."
    ) in " ".join(agents_md.split())
    arch_en = (repo_root / "docs/ARCHITECTURE.md").read_text()
    arch_zh = (repo_root / "docs/ARCHITECTURE.zh-TW.md").read_text()
    assert "channels.toml" in arch_en and "channels.toml" in arch_zh
    assert "webhook account credentials" not in arch_en
    assert "channel secrets" not in arch_en
    assert "webhook 帳號憑證" not in arch_zh


@pytest.mark.oracle_exclusive
async def test_storage_warns_on_the_smaller_tablespace_quota(db: Sandbox) -> None:
    """A tablespace quota tighter than quota_gb is the limit doctor warns against.

    The quota is set on a tablespace this test creates. Altering the quota of the
    shared default tablespace takes that tablespace's enqueue exclusively, and any
    session using the tablespace holds the same enqueue in share.
    """
    async with db.connection() as conn:
        used = await ops.storage(conn)
        tablespace = await one(conn, "select default_tablespace from user_users")
    assert used > 0
    assert tablespace is not None
    original = str(tablespace["default_tablespace"])
    quota_bytes = max(used // 2, 1)
    configured = int(db.config.quota_gb * 1024**3)
    assert quota_bytes < configured
    assert used / configured * 100 < 80
    doctor = Doctor(Settings(databases_file=db.path))
    private = "GLMQ_" + uuid.uuid4().hex[:12].upper()
    created = False
    switched = False
    try:
        async with oracledb.connect_async(**admin_args()) as admin:
            place = await one(
                admin,
                """select file_name from dba_data_files
                where tablespace_name=:ts and rownum=1""",
                {"ts": original},
            )
            assert place is not None
            directory = str(place["file_name"]).rsplit("/", 1)[0]
            datafile = f"{directory}/{private}.dbf"
            if not datafile.startswith("/") or "'" in datafile:
                raise RuntimeError("unexpected datafile path")
            # This database refuses a datafile smaller than 784 blocks.
            await execute(
                admin,
                f"create tablespace {identifier(private)} datafile '{datafile}' size 16m "
                "autoextend off",
            )
            created = True
            user = identifier(db.config.user)
            await execute(admin, f"alter user {user} default tablespace {identifier(private)}")
            switched = True
            await execute(admin, f"alter user {user} quota {quota_bytes} on {identifier(private)}")
        await doctor.database(db.slug, db.config, None, None)
        found = check(doctor.report, "database.storage")
        assert found.status == "warning", found.message["en"]
        assert found.metrics["database_quota_bytes"] < configured
        assert found.metrics["quota_bytes"] == min(
            found.metrics["database_quota_bytes"], configured
        )
        assert found.metrics["quota_bytes"] < configured
        assert found.metrics["used_bytes"] / found.metrics["quota_bytes"] * 100 >= 80
        assert "smaller" in found.message["en"]
        assert "較小" in found.message["zh-Hant"]
    finally:
        try:
            async with oracledb.connect_async(**admin_args()) as admin:
                user = identifier(db.config.user)
                if switched:
                    await execute(
                        admin, f"alter user {user} default tablespace {identifier(original)}"
                    )
                if created:
                    await execute(
                        admin,
                        f"drop tablespace {identifier(private)} including contents and datafiles",
                    )
        finally:
            await doctor.registry.close()


@pytest.mark.oracle_exclusive
async def test_storage_ok_when_unlimited_privilege_has_no_quota_row(db: Sandbox) -> None:
    """UNLIMITED TABLESPACE with no quota row is the configured size, not zero bytes."""
    async with db.connection() as conn:
        tablespace = await one(conn, "select default_tablespace from user_users")
        had_privilege = await one(
            conn, "select privilege from session_privs where privilege='UNLIMITED TABLESPACE'"
        )
    assert tablespace is not None
    original = str(tablespace["default_tablespace"])
    configured = int(db.config.quota_gb * 1024**3)
    private = "GLMQ_" + uuid.uuid4().hex[:12].upper()
    created = False
    switched = False
    granted = False
    doctor: Doctor | None = None
    user = identifier(db.config.user)
    try:
        async with oracledb.connect_async(**admin_args()) as admin:
            place = await one(
                admin,
                """select file_name from dba_data_files
                where tablespace_name=:ts and rownum=1""",
                {"ts": original},
            )
            assert place is not None
            directory = str(place["file_name"]).rsplit("/", 1)[0]
            datafile = f"{directory}/{private}.dbf"
            if not datafile.startswith("/") or "'" in datafile:
                raise RuntimeError("unexpected datafile path")
            await execute(
                admin,
                f"create tablespace {identifier(private)} datafile '{datafile}' size 16m "
                "autoextend off",
            )
            created = True
            await execute(admin, f"alter user {user} default tablespace {identifier(private)}")
            switched = True
            if had_privilege is None:
                await execute(admin, f"grant unlimited tablespace to {user}")
                granted = True
        await db.registry.close()
        async with db.connection() as conn:
            missing = await one(
                conn,
                """select max_bytes from user_ts_quotas
                where tablespace_name=(select default_tablespace from user_users)""",
            )
            privilege = await one(
                conn, "select privilege from session_privs where privilege='UNLIMITED TABLESPACE'"
            )
        assert missing is None
        assert privilege is not None
        doctor = Doctor(Settings(databases_file=db.path))
        await doctor.database(db.slug, db.config, None, None)
        found = check(doctor.report, "database.storage")
        assert found.status == "ok", found.message["en"]
        assert "0 bytes" not in found.message["en"]
        assert "0 bytes" not in found.message["zh-Hant"]
        assert f"{db.config.quota_gb:g} GiB" in found.message["en"]
        assert found.metrics["database_quota_bytes"] is None
        assert found.metrics["quota_bytes"] == configured
    finally:
        try:
            async with oracledb.connect_async(**admin_args()) as admin:
                if switched:
                    await execute(
                        admin, f"alter user {user} default tablespace {identifier(original)}"
                    )
                if granted:
                    try:
                        await execute(admin, f"revoke unlimited tablespace from {user}")
                    except oracledb.Error as exc:
                        if error_code(exc) != 1952:
                            raise
                if created:
                    await execute(
                        admin,
                        f"drop tablespace {identifier(private)} including contents and datafiles",
                    )
        finally:
            if doctor is not None:
                await doctor.registry.close()
            await db.registry.close()


async def test_storage_says_unknown_when_the_quota_cannot_be_read(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(conn: object) -> int | None:
        raise oracledb.DatabaseError("quota view unavailable")

    monkeypatch.setattr("glm.ops.doctor.ops.tablespace_quota", unreadable)
    doctor = Doctor(Settings(databases_file=db.path))
    try:
        await doctor.database(db.slug, db.config, None, None)
        found = check(doctor.report, "database.storage")
        assert found.status == "warning"
        assert "unknown" in found.message["en"]
        assert "未知" in found.message["zh-Hant"]
        assert "20 GiB" not in found.message["en"]
        assert found.metrics["database_quota_bytes"] is None
    finally:
        await doctor.registry.close()


@pytest.mark.parametrize("guide", ["INSTALL.md", "INSTALL.zh-TW.md"])
def test_documented_chat_instruction_cost(guide: str) -> None:
    text = (Path(__file__).resolve().parents[3] / "docs" / guide).read_text()
    documented = re.search(r"`max_input_tokens`[^\n]*?\*\*(\d+)\*\*", text)
    assert documented
    assert int(documented[1]) == pytest.approx(estimate_tokens(SYSTEM), rel=0.10)


async def test_doctor_warns_on_low_chat_cap() -> None:
    cost = estimate_tokens(SYSTEM)
    path = Path(os.environ["GLM_MODELS_FILE"])
    await asyncio.to_thread(
        path.write_text,
        f"""
[profiles.small]
provider = "fake"
max_input_tokens = {cost - 1}
[profiles.exact]
provider = "fake"
max_input_tokens = {cost}
[defaults]
chat = "small"
""",
    )
    doctor = Doctor()
    await doctor.model_checks(spend=False)
    assert check(doctor.report, "models.config", None).status == "ok"
    assert check(doctor.report, "models.profile.exact", None).status == "ok"
    small = check(doctor.report, "models.profile.small", None)
    assert small.status == "warning"
    for language in ("en", "zh-Hant"):
        assert str(cost) in small.message[language]
        assert small.action and "max_input_tokens" in small.action[language]
