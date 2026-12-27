# ruff: noqa: ASYNC221, ASYNC240
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox

from glm.ops import environment
from glm.ops.service import wait_api


@pytest.fixture(autouse=True)
def isolated_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Installed subprocesses inherit a deterministic model, never a host CLI subscription.
    path = tmp_path / "ops-test-models.toml"
    path.write_text('[profiles.test]\nprovider="fake"\n[defaults]\nchat="test"\nfast="test"\n')
    path.chmod(0o600)
    monkeypatch.setenv("GLM_MODELS_FILE", str(path))


def _free_port() -> int:
    # Concurrent suites must not both select the first port in the same reserved block.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _install_env(
    temp_home: Path, port: int | None = None, web_src: Path | None = None
) -> dict[str, str]:
    actual_port = port if port is not None else int(os.environ.get("GLM_PORT", "18520"))
    real_home = Path.home()
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(temp_home),
            "GLM_INSTALL_ROOT": str(temp_home / ".local/share/google-lm"),
            "GLM_CONFIG_DIR": str(temp_home / ".config/google-lm"),
            "GLM_DATABASES_FILE": str(temp_home / ".config/google-lm/databases.toml"),
            "GLM_PORT": str(actual_port),
            "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(real_home / ".cache/uv"),
            "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR")
            or str(real_home / ".local/share/uv/python"),
            "GLM_SKIP_WEB_BUILD": "1",
            "GLM_UV_SYNC_ARGS": "--offline",
        }
    )
    if web_src is not None:
        env["GLM_WEB_DIST_SOURCE"] = str(web_src)
    return env


def test_install_check_is_side_effect_free_and_detects_missing_tools(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / "deploy/install.sh"
    temp_home = tmp_path / "check-home"
    env = _install_env(temp_home)

    res = subprocess.run(
        [str(script), "--check", "--local-db"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "Requirements present." in res.stdout
    assert not temp_home.exists()

    # Missing tool check (empty PATH except /bin where uv/pnpm do not live)
    bad_env = {**env, "PATH": str(tmp_path / "empty-bin")}
    (tmp_path / "empty-bin").mkdir()
    for basic in ("dirname", "pwd", "bash", "env"):
        for search_dir in ("/usr/bin", "/bin"):
            candidate = Path(search_dir) / basic
            if candidate.exists():
                (tmp_path / "empty-bin" / basic).symlink_to(candidate)
                break
    missing = subprocess.run(
        [str(script), "--check"],
        env=bad_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert missing.returncode == 1
    assert "Missing " in missing.stdout
    assert not temp_home.exists()


def _make_web_dist(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "web-dist-src"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<!doctype html><title>google-lm</title>\n")
    return dist_dir


@pytest.mark.parametrize("missing", ["node24", "seccomp", "both"])
@pytest.mark.parametrize("args", [["--check"], []])
def test_installer_requires_page_runtime(tmp_path: Path, missing: str, args: list[str]) -> None:
    fake = tmp_path / "bin"
    fake.mkdir()
    if missing in {"node24", "both"}:
        node = fake / "node"
        node.write_text(
            f"#!{sys.executable}\nimport subprocess,sys\n"
            f"raise SystemExit(subprocess.call([{shutil.which('node')!r}, '-e', "
            "\"Object.defineProperty(process.versions,'node',{value:'22.0.0'});\"+sys.argv[2]]))\n"
        )
        node.chmod(0o755)
    if missing in {"seccomp", "both"}:
        uv = fake / "uv"
        unavailable = fake / "python-no-seccomp"
        unavailable.write_text("#!/bin/sh\nexit 1\n")
        unavailable.chmod(0o755)
        uv.write_text(f'#!/bin/sh\nprintf "%s\\n" "{unavailable}"\n')
        uv.chmod(0o755)
    env = _install_env(tmp_path / "home")
    env["PATH"] = f"{fake}:{env['PATH']}"
    result = subprocess.run(
        [str(_repo_root() / "deploy/install.sh"), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    if missing in {"node24", "both"}:
        assert "Node 24" in result.stdout
        assert "頁面轉譯需要 Node 24 以上版本" in result.stdout
        assert "請安裝 Node 24 LTS" in result.stdout
    if missing in {"seccomp", "both"}:
        assert "libseccomp" in result.stdout
        assert "隔離的頁面轉譯器需要 Linux libseccomp" in result.stdout
        assert "請安裝 libseccomp2" in result.stdout
    assert "install" in result.stdout.lower()
    assert not (tmp_path / "home").exists()
    assert not (tmp_path / "home/.local/bin/glm").exists()


def _run_install_script(script: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_install_creates_a_private_persistent_session_secret(tmp_path: Path) -> None:
    temp_home = tmp_path / "home"
    env = _install_env(temp_home, web_src=_make_web_dist(tmp_path))
    env.pop("GLM_SESSION_SECRET", None)
    env["UV_OFFLINE"] = "1"
    config_dir = temp_home / ".config/google-lm"
    config_dir.mkdir(parents=True, mode=0o700)
    models_file = config_dir / "models.toml"
    models_file.write_text('[profiles.test]\nprovider="fake"\n')
    models_file.chmod(0o600)

    result = _run_install_script(_repo_root() / "deploy/install.sh", env)
    assert result.returncode == 0, result.stderr
    service_file = config_dir / "service.env"
    values = environment.read(service_file)
    secret = values.get("GLM_SESSION_SECRET", "")
    valid = len(secret) >= 32 and secret != values["GLM_OWNER_TOKEN"]
    assert valid
    assert service_file.stat().st_mode & 0o777 == 0o600

    original = service_file.read_bytes()
    result = _run_install_script(_repo_root() / "deploy/install.sh", env)
    assert result.returncode == 0, result.stderr
    unchanged = service_file.read_bytes() == original
    assert unchanged


def _run_glm_version(glm_bin: Path, env: dict[str, str]) -> dict[str, object]:
    proc = subprocess.run(
        [str(glm_bin), "version", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(proc.stdout)


def _configure_installed_workspace(
    config_dir: Path, db_path: Path, port: int
) -> tuple[str, dict[str, str]]:
    service_env = environment.read(config_dir / "service.env")
    owner_token = service_env["GLM_OWNER_TOKEN"]
    assert len(owner_token) >= 32

    (config_dir / "databases.toml").write_text(db_path.read_text())
    (config_dir / "databases.toml").chmod(0o600)
    (config_dir / "models.toml").write_text(
        '[profiles.test]\nprovider = "fake"\n\n[defaults]\nchat = "test"\nfast = "test"\n'
    )
    (config_dir / "models.toml").chmod(0o600)
    return owner_token, service_env


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _verify_installed_files(temp_home: Path) -> tuple[Path, Path]:
    glm_bin = temp_home / ".local/bin/glm"
    install_root = temp_home / ".local/share/google-lm"
    config_dir = temp_home / ".config/google-lm"
    assert glm_bin.is_symlink() and glm_bin.exists()
    assert (install_root / "current/bin/glm").exists()
    assert (install_root / "venv/bin/glm").exists()
    assert (install_root / "source").is_symlink()
    assert (config_dir.stat().st_mode & 0o777) == 0o700
    assert ((config_dir / "databases.toml").stat().st_mode & 0o777) == 0o600
    assert not (config_dir / "models.toml").exists()
    assert ((config_dir / "models.toml.example").stat().st_mode & 0o777) == 0o600
    assert ((config_dir / "service.env").stat().st_mode & 0o777) == 0o600
    return glm_bin, config_dir


@pytest.mark.onnx
async def test_full_install_into_temporary_home_and_end_to_end_answer(
    raw_db: Sandbox, tmp_path: Path
) -> None:
    db = raw_db
    repo_root = _repo_root()
    web_src = _make_web_dist(tmp_path)
    script = repo_root / "deploy/install.sh"
    temp_home = tmp_path / "fresh-home"
    port = _free_port()
    env = _install_env(temp_home, port=port, web_src=web_src)

    t0 = time.perf_counter()
    res = _run_install_script(script, env)
    install_s = time.perf_counter() - t0
    assert res.returncode == 0, f"install.sh failed:\n{res.stdout}\n{res.stderr}"

    glm_bin, config_dir = _verify_installed_files(temp_home)

    ver_info = _run_glm_version(glm_bin, env)
    metadata = tomllib.loads((script.parent.parent / "server/pyproject.toml").read_text())
    assert ver_info["version"] == metadata["project"]["version"]
    assert isinstance(ver_info["commit"], str) and len(ver_info["commit"]) >= 7
    assert ver_info["built_at"] is not None
    assert ver_info["web_built_at"] is not None

    owner_token, _ = _configure_installed_workspace(config_dir, db.path, port)
    up_env = {
        **env,
        "GLM_HOST": "127.0.0.1",
        "GLM_PORT": str(port),
        "GLM_OWNER_TOKEN": owner_token,
        "GLM_DATABASES_FILE": str(config_dir / "databases.toml"),
        "GLM_MODELS_FILE": str(config_dir / "models.toml"),
        "GLM_SESSION_LIMIT": "10000",
    }
    for arguments in (
        [
            "db",
            "bootstrap",
            "test",
            "--admin-user",
            os.environ["GLM_TEST_ADMIN_USER"],
            "--admin-password-env",
            "GLM_TEST_ADMIN_PASSWORD",
        ],
        ["db", "init", "test", "--title", "Guide 😀𠮷 研究工作區"],
    ):
        result = subprocess.run(
            [str(glm_bin), *arguments],
            env=up_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        print("GUIDE: glm " + " ".join(arguments))
        print(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
    proc = await asyncio.create_subprocess_exec(
        str(glm_bin),
        "up",
        env=up_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        await wait_api("127.0.0.1", port, seconds=25)
        fake_bin = tmp_path / "service-tools"
        fake_bin.mkdir()
        for tool, script_text in (
            ("systemctl", '#!/bin/sh\nprintf "fake-systemctl %s\\n" "$*"\n'),
            ("loginctl", '#!/bin/sh\nprintf "yes\\n"\n'),
        ):
            tool_path = fake_bin / tool
            tool_path.write_text(script_text)
            tool_path.chmod(0o755)
        installed = subprocess.run(
            [str(glm_bin), "service", "install", "--backup-dir", str(temp_home / "backups")],
            env={**up_env, "PATH": f"{fake_bin}:{up_env['PATH']}"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
        )
        print("GUIDE: glm up (real foreground supervisor, stopped by this test)")
        print("GUIDE: glm service install --backup-dir <temporary-home>/backups (fake systemctl)")
        print(installed.stdout)
        assert installed.returncode == 0, installed.stdout + installed.stderr
        headers = {"Authorization": f"Bearer {owner_token}"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=20.0, trust_env=False
        ) as client:
            root_health = await client.get("/health")
            assert root_health.status_code == 200
            assert root_health.json() == {"status": "ok"}

            src_resp = await client.post(
                "/api/v1/notebooks/test/sources",
                json={
                    "kind": "note",
                    "title": "Install Note",
                    "text": "# Install Note\n\nSolar panels convert sunlight into electricity.\n",
                },
            )
            assert src_resp.status_code == 202, src_resp.text
            src_id = src_resp.json()["source"]["id"]

            # Wait for the supervised worker inside `glm up` to finish ingesting the source.
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                s_get = await client.get(f"/api/v1/notebooks/test/sources/{src_id}")
                if s_get.status_code == 200 and s_get.json()["status"] == "ready":
                    break
                await asyncio.sleep(0.2)  # noqa: ASYNC110
            else:
                raise AssertionError("Supervised worker did not ingest source within 20s")

            ask_resp = await client.post(
                "/api/v1/notebooks/test/ask",
                json={"question": "What do solar panels convert sunlight into?"},
            )
            assert ask_resp.status_code == 200, ask_resp.text
            assert "electricity" in ask_resp.json()["message"]["content"].lower()
            total_s = time.perf_counter() - t0
            metrics = {
                "install_s": round(install_s, 2),
                "total_to_first_answer_s": round(total_s, 2),
            }
            print(f"\nINSTALL_E2E_TIMING_S={json.dumps(metrics)}")
    finally:
        with contextlib_suppress_lookup():
            os.killpg(proc.pid, signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=15)


class contextlib_suppress_lookup:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> bool:
        return exc_type is not None and issubclass(exc_type, ProcessLookupError)


async def test_db_migrate_all_skips_unreachable_and_reports_per_notebook(
    db: Sandbox, tmp_path: Path
) -> None:
    from glm.db.sql import execute

    async with db.connection() as conn:
        await execute(conn, "drop table ops_worker")
        await execute(conn, "delete from schema_migrations where version=93")
        await execute(conn, "delete from schema_migration_steps where version=93")
        await conn.commit()

    db_file = tmp_path / "databases.toml"
    db_file.write_text(
        db.path.read_text() + '\n[databases.sleeping]\ndsn = "127.0.0.1:1/absent"\n'
        'user = "GLMT_SLEEP"\npassword = "unused"\n'
    )
    db_file.chmod(0o600)
    glm_exe = str(Path(os.environ.get("VIRTUAL_ENV", sys.prefix)) / "bin/glm")
    if not Path(glm_exe).exists():
        glm_exe = str(Path(__file__).resolve().parents[2] / ".venv/bin/glm")
    env = {
        **os.environ,
        "GLM_DATABASES_FILE": str(db_file),
    }
    # Keep the normal connection budget for the real notebook. Port 1 refuses
    # immediately; a one-second budget also misclassifies a busy healthy database.

    first = subprocess.run(
        [glm_exe, "db", "migrate", "--all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert "test: migrated 093" in first.stdout
    assert "sleeping: unreachable:" in first.stdout

    second = subprocess.run(
        [glm_exe, "db", "migrate", "--all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "test: up to date" in second.stdout
    assert "sleeping: unreachable:" in second.stdout

    async with db.connection() as conn:
        await execute(
            conn, "update schema_migrations set checksum=rpad('bad',64,'0') where version=93"
        )
        await conn.commit()

    third = subprocess.run(
        [glm_exe, "db", "migrate", "--all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert third.returncode == 1
    assert "test: failed:" in (third.stdout + third.stderr)


def test_upgrade_arguments_and_fetch_errors(tmp_path: Path) -> None:
    repo_root = _repo_root()
    script = repo_root / "deploy/upgrade.sh"
    temp_home = tmp_path / "arg-home"
    env = _install_env(temp_home)

    # Unknown option starting with '-' must exit 2 with usage before touching anything.
    bad_opt = subprocess.run(
        [str(script), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert bad_opt.returncode == 2
    assert "Usage:" in (bad_opt.stderr + bad_opt.stdout)
    assert not temp_home.exists()

    # More than one positional ref must exit 2 with usage.
    two_refs = subprocess.run(
        [str(script), "HEAD", "main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert two_refs.returncode == 2
    assert "Usage:" in (two_refs.stderr + two_refs.stdout)


async def test_upgrade_lifecycle_order_unreachable_and_failing_migration_and_pruning(
    db: Sandbox, tmp_path: Path
) -> None:
    from glm.db.sql import execute
    from glm.ops.service import Installation

    repo_root = _repo_root()
    web_src = tmp_path / "web-src"
    web_src.mkdir()
    (web_src / "index.html").write_text("<!doctype html><title>google-lm</title>\n")
    temp_home = tmp_path / "upgrade-home"
    port = _free_port()
    env = {
        **_install_env(temp_home, port=port),
        "GLM_WEB_DIST_SOURCE": str(web_src),
    }

    # Clone into a temporary git repo so we can test remote fetch failure & checkout tracking.
    clone_dir = tmp_path / "checkout"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(repo_root), str(clone_dir)],
        check=True,
        timeout=30,
    )
    wt_diff = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--binary", "HEAD"],
        capture_output=True,
        check=True,
    )
    if wt_diff.stdout:
        subprocess.run(
            ["git", "-C", str(clone_dir), "apply", "--index"],
            input=wt_diff.stdout,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(clone_dir), "commit", "-q", "-m", "sync working tree"],
            check=True,
        )

    install_res = _run_install_script(clone_dir / "deploy/install.sh", env)
    assert install_res.returncode == 0, install_res.stdout + install_res.stderr
    clone_status_after_install = subprocess.run(
        ["git", "-C", str(clone_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert clone_status_after_install.stdout == ""
    install_root = temp_home / ".local/share/google-lm"
    config_dir = temp_home / ".config/google-lm"
    assert (install_root / "source").is_symlink()
    assert (install_root / "source").resolve() == clone_dir.resolve()
    old_release = (install_root / "current").resolve()

    # Configure databases (one reachable needing migration 093, one unreachable sleeping DB).
    async with db.connection() as conn:
        await execute(conn, "drop table ops_worker")
        await execute(conn, "delete from schema_migrations where version=93")
        await execute(conn, "delete from schema_migration_steps where version=93")
        await conn.commit()
    (config_dir / "databases.toml").write_text(
        db.path.read_text() + '\n[databases.sleeping]\ndsn = "127.0.0.1:1/absent"\n'
        'user = "GLMT_SLEEP"\npassword = "unused"\n'
    )
    (config_dir / "databases.toml").chmod(0o600)
    # Remove models.toml and ensure no CLI runner is on PATH so doctor reports a model failure.
    (config_dir / "models.toml").unlink(missing_ok=True)

    # Install owned units including backup service + timer.
    unit_dir = temp_home / ".config/systemd/user"
    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=config_dir)
    inst.write(
        inst.render(backup_dir=temp_home / "backups"),
        {
            "GLM_HOST": "127.0.0.1",
            "GLM_PORT": str(port),
            "GLM_BACKUP_DIR": str(temp_home / "backups"),
        },
    )

    # Fake systemctl modelling unit states: main service active, backup service inactive,
    # timer active.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    state_file = tmp_path / "main-unit.state"
    state_file.write_text("active\n")
    events_file = tmp_path / "events.log"
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "systemctl $*" >> "{events_file}"\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "show" ]]; then\n'
        '    if [[ "$*" == *"google-lm-backup.service"* ]]; then\n'
        "      echo ActiveState=inactive; exit 0\n"
        "    fi\n"
        f'    echo "ActiveState=$(cat "{state_file}")"; exit 0\n'
        "  fi\n"
        '  if [[ "$arg" == "status" ]]; then\n'
        '    if [[ "$*" == *"google-lm-backup.service"* ]]; then\n'
        '      echo "google-lm-backup.service: inactive (dead)"; exit 3\n'
        "    fi\n"
        f'    [[ "$(cat "{state_file}")" == "active" ]] && exit 0 || exit 3\n'
        "  fi\n"
        '  if [[ "$arg" == "stop" ]]; then\n'
        f'    echo "inactive" > "{state_file}"; exit 0\n'
        "  fi\n"
        '  if [[ "$arg" == "restart" || "$arg" == "start" ]]; then\n'
        f'    echo "active" > "{state_file}"; exit 0\n'
        "  fi\n"
        "done\n"
        "exit 0\n"
    )
    systemctl.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    # The unreachable fixture refuses immediately; retain the real notebook's
    # production connection budget so it reaches the corrupt-migration assertion.
    env["GLM_UPGRADE_EVENTS_FILE"] = str(events_file)

    # Unknown ref must fail with exit 2 before staging anything.
    before_releases = set((install_root / "releases").iterdir())
    bad_ref = subprocess.run(
        [
            str(install_root / "current/bin/glm"),
            "service",
            "upgrade",
            "--no-fetch",
            "no-such-ref-xyz",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_ref.returncode == 2
    assert "no-such-ref-xyz" in (bad_ref.stderr + bad_ref.stdout)
    assert set((install_root / "releases").iterdir()) == before_releases

    # Failed git fetch must stop the upgrade with git's error message unless --no-fetch is passed.
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_dir),
            "remote",
            "set-url",
            "origin",
            str(tmp_path / "missing-remote.git"),
        ],
        check=True,
    )
    bad_fetch = subprocess.run(
        [str(install_root / "current/bin/glm"), "service", "upgrade"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_fetch.returncode != 0
    assert set((install_root / "releases").iterdir()) == before_releases

    # Start a minimal health responder so wait_api succeeds when the service restarts.
    async def _handle_health(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1024)
        events_file.open("a").write("health_check\n")
        body = b'{"status":"ok"}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(_handle_health, "127.0.0.1", port)
    try:
        # Create an older leftover release and staged source dir to verify pruning.
        old_leftover = install_root / "releases/release-OLD00000"
        old_leftover.mkdir()
        (old_leftover / "dummy.bin").write_bytes(b"x" * 4096)
        stale_source = install_root / "releases/source-STALE000"
        stale_source.mkdir()
        (stale_source / "dummy.bin").write_bytes(b"y" * 4096)

        up_proc = await asyncio.create_subprocess_exec(
            str(install_root / "current/bin/glm"),
            "service",
            "upgrade",
            "--no-fetch",
            "HEAD",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        up_out_b, up_err_b = await asyncio.wait_for(up_proc.communicate(), timeout=120)
        up_out = up_out_b.decode() + up_err_b.decode()
        assert up_proc.returncode == 0, up_out

        new_release = (install_root / "current").resolve()
        assert new_release != old_release
        assert (install_root / "venv").resolve() == new_release
        assert state_file.read_text().strip() == "active"

        # Additive migration completes while the old service continues serving.
        events = events_file.read_text().splitlines()
        stop_idx = next(i for i, e in enumerate(events) if "stop" in e and "google-lm.service" in e)
        migrate_idx = next(i for i, e in enumerate(events) if e == "migrate")
        flip_idx = next(i for i, e in enumerate(events) if e == "flip")
        refresh_idx = next(i for i, e in enumerate(events) if e == "refresh")
        restart_idx = next(
            i for i, e in enumerate(events) if "restart" in e and "google-lm.service" in e
        )
        health_idx = next(
            i for i, e in enumerate(events) if e == "health_check" and i > restart_idx
        )
        assert migrate_idx < stop_idx < flip_idx < refresh_idx < restart_idx < health_idx, events

        # Skipped unreachable notebook reported, doctor attention heading printed, leftovers pruned.
        assert "sleeping: unreachable:" in up_out
        assert "glm db migrate" in up_out
        assert "Freed " in up_out
        remaining = {p.resolve() for p in (install_root / "releases").iterdir()}
        assert remaining == {new_release, old_release}
        assert not list((install_root / "releases").glob("**/node_modules"))
        clone_status_after_upgrade = subprocess.run(
            ["git", "-C", str(clone_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert clone_status_after_upgrade.stdout == ""

        # Now corrupt reachable DB migration checksum and verify failed migration keeps links
        # and restarts old release.
        async with db.connection() as conn:
            await execute(
                conn, "update schema_migrations set checksum=rpad('bad',64,'0') where version=93"
            )
            await conn.commit()
        fail_proc = await asyncio.create_subprocess_exec(
            str(install_root / "current/bin/glm"),
            "service",
            "upgrade",
            "--no-fetch",
            "HEAD",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        f_out_b, f_err_b = await asyncio.wait_for(fail_proc.communicate(), timeout=120)
        f_out = f_out_b.decode() + f_err_b.decode()
        assert fail_proc.returncode == 1, f_out
        assert "test: failed:" in f_out
        assert (install_root / "current").resolve() == new_release
        assert (install_root / "venv").resolve() == new_release
        assert state_file.read_text().strip() == "active"

        # Remove the source checkout and verify `glm service upgrade` reports it clearly.
        shutil.rmtree(clone_dir)
        gone = subprocess.run(
            [str(install_root / "current/bin/glm"), "service", "upgrade"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert gone.returncode == 1
        assert "deploy/upgrade.sh" in (gone.stderr + gone.stdout)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    ("override", "mismatch", "extras"),
    [
        (None, False, ["cloud", "discord", "speech-edge"]),
        ("", False, []),
        ("--extra discord", False, ["discord"]),
        (None, True, ["cloud", "discord", "speech-edge"]),
    ],
)
def test_staged_install_extras(
    tmp_path: Path, override: str | None, mismatch: bool, extras: list[str]
) -> None:
    # Stage in a private tree: the real installer prunes web/node_modules during staging.
    stage = tmp_path / "stage"
    for relative in (
        "deploy/install.sh",
        "deploy/stamp.py",
        "server/pyproject.toml",
        "server/src/glm/pages/sandbox.py",
        "server/src/glm/pages/renderer.mjs",
    ):
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_repo_root() / relative, target)
    (stage / "REVISION").write_text("fixture")
    env = _install_env(tmp_path / "home", web_src=_make_web_dist(tmp_path))
    root = Path(env["GLM_INSTALL_ROOT"])
    previous = root / "releases/old"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(previous)], check=True, timeout=15
    )
    (root / "current").symlink_to(previous)
    site = previous / "lib/python3.12/site-packages"
    for package in ("oci", "discord_py", "edge_tts"):
        (site / f"{package}-1.dist-info").mkdir()

    uv = tmp_path / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        """import json, os, shutil, sys
from pathlib import Path
if sys.argv[1] == "python":
    print(sys.executable)
    sys.exit()
assert sys.argv[1] == "sync"
old = Path(os.environ["GLM_INSTALL_ROOT"]) / "current"
new = Path(os.environ["UV_PROJECT_ENVIRONMENT"])
Path(os.environ["GLM_STAGE_OUT"] + ".args").write_text(json.dumps(sys.argv[2:]))
shutil.copytree(old, new, dirs_exist_ok=True, symlinks=True)
site = new / "lib/python3.12/site-packages"
(site / "glm.py").touch()
if os.environ["DROP_FEATURE"] == "1":
    (site / "edge_tts-1.dist-info").rmdir()
"""
    )
    uv.chmod(0o755)
    output = stage / "NEW_RELEASE"
    env.update(
        PATH=f"{tmp_path}:{env['PATH']}",
        GLM_INSTALL_STAGE="1",
        GLM_STAGE_OUT=str(output),
        DROP_FEATURE=str(int(mismatch)),
    )
    if override is None:
        env.pop("GLM_UV_SYNC_ARGS")
    else:
        env["GLM_UV_SYNC_ARGS"] = override
    result = _run_install_script(stage / "deploy/install.sh", env)
    assert result.returncode == int(mismatch), result.stdout + result.stderr
    args = json.loads(output.with_suffix(".args").read_text())
    assert args[args.index("3.12") + 1 :] == [arg for extra in extras for arg in ("--extra", extra)]
    assert (root / "current").resolve() == previous
    if mismatch:
        assert "did not preserve optional features" in result.stderr
        assert not output.exists()
        assert list((root / "releases").iterdir()) == [previous]
    else:
        assert (Path(output.read_text().strip()) / "bin/python").is_file()
