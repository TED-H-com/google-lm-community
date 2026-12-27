import asyncio
import os
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from conftest import Sandbox
from port_support import ephemeral_ports
from typer.testing import CliRunner

from glm.cli.main import app as cli_app
from glm.db import models
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.ingest import service as ingest_service
from glm.jobs.worker import Worker
from glm.ops import environment
from glm.ops.service import Installation, wait_api

runner = CliRunner()


def test_service_install_ignores_empty_and_trims_surrounding_whitespace_owner_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops import service

    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(cfg / "databases.toml"))
    monkeypatch.setenv("GLM_OWNER_TOKEN", "   ")
    monkeypatch.setenv("GLM_SESSION_SECRET", "s" * 48)
    installation = Installation(directory=tmp_path / "units", config=cfg)
    monkeypatch.setattr(service, "Installation", lambda *_args: installation)
    monkeypatch.setattr(installation, "control", lambda *_args, **_kwargs: None)

    async def ready(_host: str, _port: int) -> None:
        return None

    monkeypatch.setattr(service, "wait_api", ready)
    result = runner.invoke(cli_app, ["service", "install"])
    assert result.exit_code == 0
    saved = environment.read(installation.env_file).get("GLM_OWNER_TOKEN")
    assert saved is not None and len(saved) >= 32

    cfg2 = tmp_path / "config2"
    cfg2.mkdir(mode=0o700)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg2))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(cfg2 / "databases.toml"))
    monkeypatch.setenv("GLM_OWNER_TOKEN", "  trimmed-owner-token  ")
    installation2 = Installation(directory=tmp_path / "units2", config=cfg2)
    monkeypatch.setattr(service, "Installation", lambda *_args: installation2)
    monkeypatch.setattr(installation2, "control", lambda *_args, **_kwargs: None)
    result2 = runner.invoke(cli_app, ["service", "install"])
    assert result2.exit_code == 0
    assert environment.read(installation2.env_file).get("GLM_OWNER_TOKEN") == "trimmed-owner-token"


@pytest.mark.parametrize("configured", [False, True])
def test_service_install_persists_session_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    from glm.ops import service

    cfg = tmp_path / "config"
    cfg.mkdir(mode=0o700)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    secret = secrets.token_urlsafe(48)
    if configured:
        monkeypatch.setenv("GLM_SESSION_SECRET", secret)
    else:
        monkeypatch.delenv("GLM_SESSION_SECRET", raising=False)
    installation = Installation(directory=tmp_path / "units", config=cfg)
    monkeypatch.setattr(service, "Installation", lambda *_args: installation)
    monkeypatch.setattr(installation, "control", lambda *_args, **_kwargs: None)

    async def ready(_host: str, _port: int) -> None:
        pass

    monkeypatch.setattr(service, "wait_api", ready)
    preview = runner.invoke(cli_app, ["service", "install", "--print"])
    assert preview.exit_code == 0, preview.output
    assert not installation.env_file.exists()

    result = runner.invoke(cli_app, ["service", "install"])
    assert result.exit_code == 0, result.output
    values = environment.read(installation.env_file)
    saved = values.get("GLM_SESSION_SECRET", "")
    valid = len(saved) >= 32 and saved != values["GLM_OWNER_TOKEN"]
    assert valid
    if configured:
        matches = saved == secret
        assert matches
    hidden = saved not in result.output and saved not in preview.output
    assert hidden

    again = runner.invoke(cli_app, ["service", "install"])
    assert again.exit_code == 0, again.output
    unchanged = environment.read(installation.env_file)["GLM_SESSION_SECRET"] == saved
    assert unchanged


@pytest.mark.parametrize("preview", [True, False])
def test_install_reports_effective_environment_and_overridden_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview: bool
) -> None:
    from glm.ops import service

    cfg = tmp_path / "config"
    cfg.mkdir()
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")
    existing = {
        "GLM_HOST": "127.0.0.1",
        "GLM_PORT": "18001",
        "GLM_PUBLIC_URL": "https://existing.example",
        "GLM_BACKUP_DIR": str(tmp_path / "old-backups"),
        "GLM_BACKUP_KEEP": "11",
        "GLM_OWNER_TOKEN": "owner-private-value",
        "OPENAI_API_KEY": "api-private-value",
        "CUSTOM_CREDENTIAL": "custom-private-value",
    }
    env = cfg / "service.env"
    env.write_text("".join(f"{k}={environment.quote(v)}\n" for k, v in existing.items()))
    original = env.read_text()
    installation = Installation(directory=tmp_path / "units", config=cfg)
    monkeypatch.setattr(service, "Installation", lambda *_args: installation)
    monkeypatch.setattr(installation, "control", lambda *_args, **_kwargs: None)
    ready = []

    async def wait(host: str, port: int) -> None:
        ready.append((host, port))

    monkeypatch.setattr(service, "wait_api", wait)
    result = runner.invoke(
        cli_app,
        [
            "service",
            "install",
            *(["--print"] if preview else []),
            "--host",
            "0.0.0.0",
            "--port",
            "18002",
            "--public-url",
            "https://proposed.example",
            "--backup-dir",
            str(tmp_path / "new-backups"),
            "--backup-keep",
            "3",
        ],
    )
    assert result.exit_code == 0, result.output
    notice = next(line for line in result.output.splitlines() if "override" in line)
    for flag in ("--host", "--port", "--public-url", "--backup-dir", "--backup-keep"):
        assert flag in notice
    for secret in ("owner-private-value", "api-private-value", "custom-private-value"):
        assert secret not in result.output
    if preview:
        assert 'GLM_PORT="18001"' in result.output
        assert 'GLM_PORT="18002"' not in result.output
        assert 'GLM_OWNER_TOKEN="<redacted>"' in result.output
        assert 'OPENAI_API_KEY="<redacted>"' in result.output
        assert 'CUSTOM_CREDENTIAL="<redacted>"' in result.output
        assert env.read_text() == original
        assert not (tmp_path / "units").exists()
        assert not ready
    else:
        assert environment.read(env).items() >= existing.items()
        assert ready == [("127.0.0.1", 18001)]
        assert "Application: https://existing.example" in result.output
    # Backup flags already live directly in ExecStart; retain that existing precedence.
    units = installation.render(backup_dir=tmp_path / "new-backups", keep=3)
    backup = units["google-lm-backup.service"]
    if preview:
        assert backup in result.output
    else:
        assert (tmp_path / "units/google-lm-backup.service").read_text() == backup


def _free_port_in_range(base: int | None = None, count: int = 10) -> int:
    if os.getenv("PYTEST_XDIST_WORKER"):
        return ephemeral_ports(1)[0]
    start = base if base is not None else int(os.environ.get("GLM_PORT", "18520"))
    for port in range(start, start + count):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No free port in {start}..{start + count - 1}")


def test_rendered_units_pass_systemd_analyze_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    backup_dir = tmp_path / "backups"
    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)

    units = inst.render(backup_dir=backup_dir, keep=14, split=False)
    split_units = inst.render(backup_dir=None, keep=7, split=True)
    all_units = {**units, **split_units}
    inst.write(all_units, {"GLM_HOST": "127.0.0.1", "GLM_PORT": "18520"})

    service_text = all_units["google-lm.service"]
    assert "ProtectSystem=strict" in service_text
    assert "ProtectHome=no" in service_text
    assert "PrivateNetwork=yes" not in service_text
    assert "UMask=0077" in service_text
    assert "NoNewPrivileges=yes" in service_text
    assert "KillMode=mixed" in service_text

    timer_text = all_units["google-lm-backup.timer"]
    assert "OnCalendar=*-*-* 03:30:00" in timer_text
    assert "RandomizedDelaySec=15m" in timer_text
    assert "Persistent=yes" in timer_text

    verify = shutil.which("systemd-analyze")
    if verify is None:
        pytest.skip("systemd-analyze is not on PATH")
    paths = [str(unit_dir / name) for name in all_units]
    proc = subprocess.run(
        [verify, "verify", "--man=no", *paths],
        capture_output=True,
        text=True,
        timeout=30,
    )
    output_lines = (proc.stdout + proc.stderr).splitlines()
    unit_Diagnostics = [line for line in output_lines if any(name in line for name in all_units)]
    assert proc.returncode == 0 and not unit_Diagnostics, (
        f"systemd-analyze verify reported issues:\n{proc.stderr}\n{proc.stdout}"
    )


def test_render_rejects_control_characters_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.service import quote, quote_value

    for bad in ("\n", "\r", "\x00", "\t", "\x1b", "\x7f", "\x85"):
        with pytest.raises(ValueError, match="control"):
            quote(f"/path/with{bad}char")
        with pytest.raises(ValueError, match="control"):
            quote_value(f"/path/with{bad}char")

    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")
    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    for bad in ("\n", "\r", "\x00", "\x1f", "\x7f"):
        with pytest.raises(ValueError, match="control"):
            inst.render(backup_dir=tmp_path / f"bad{bad}backup")
    assert not unit_dir.exists()
    assert not cfg_dir.exists()


@pytest.mark.parametrize("bad_char", ["$", '"', "'", "\\", "\n", "\x7f"])
def test_render_rejects_unrunnable_executable_paths_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_char: str
) -> None:
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    bad_exe = f"/opt/glm{bad_char}dir/bin/glm"
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", bad_exe)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    with pytest.raises(ValueError) as exc_info:
        inst.render(backup_dir=tmp_path / "backups")
    msg = str(exc_info.value)
    shown_exe = bad_exe if ord(bad_char) >= 0x20 and ord(bad_char) < 0x7F else repr(bad_char)[1:-1]
    assert shown_exe in msg
    assert "systemd cannot run an executable" in msg
    assert "without" in msg
    assert not unit_dir.exists()
    assert not cfg_dir.exists()

    for extra_args in (["--print"], ["--host", "127.0.0.1", "--port", "18520"]):
        res = runner.invoke(cli_app, ["service", "install", *extra_args])
        assert res.exit_code == 1
        assert shown_exe in res.output
        assert "systemd cannot run an executable" in res.output
        assert "Traceback" not in res.output
        assert not unit_dir.exists()
        assert not cfg_dir.exists()


async def test_service_refresh_and_doctor_report_unrunnable_executable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.config import Settings
    from glm.ops.doctor import Doctor, render
    from glm.ops.settings import OpsSettings

    fake_home = tmp_path / "home"
    cfg_dir = fake_home / ".config/google-lm"
    unit_dir = fake_home / ".config/systemd/user"
    cfg_dir.mkdir(parents=True, mode=0o700)
    db_file = cfg_dir / "databases.toml"
    db_file.write_text("# Empty\n")
    db_file.chmod(0o600)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GLM_DATABASES_FILE", str(db_file))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    rendered = inst.render()
    inst.write(rendered, {"GLM_HOST": "127.0.0.1", "GLM_PORT": "18520"})
    original_unit = (unit_dir / "google-lm.service").read_text()

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        Installation,
        "control",
        lambda self, *args, capture=False: calls.append(args),
    )
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    for bad_char in ("$", '"', "'", "\\", "\x1f"):
        bad_exe = f"/opt/glm{bad_char}dir/bin/glm"
        shown = bad_exe if ord(bad_char) >= 0x20 else repr(bad_char)[1:-1]
        monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", bad_exe)

        res = runner.invoke(cli_app, ["service", "refresh"])
        assert res.exit_code == 1
        assert shown in res.output
        assert "systemd cannot run an executable" in res.output
        assert "Traceback" not in res.output
        assert (unit_dir / "google-lm.service").read_text() == original_unit
        assert calls == []

        report = await Doctor(
            Settings(databases_file=db_file), OpsSettings(config_dir=cfg_dir)
        ).run()
        units_check = next(c for c in report.checks if c.id == "service.units")
        assert units_check.status == "warning"
        # Local refresh can identify the bad path. Doctor is also returned over HTTP.
        assert "/opt/glm" not in units_check.model_dump_json()
        assert "systemd cannot run an executable" in units_check.message["en"]
        assert "GLM_SERVICE_EXECUTABLE" in units_check.message["en"]
        assert "GLM_SERVICE_EXECUTABLE" in units_check.message["zh-Hant"]
        assert units_check.action is not None
        assert "glm service refresh" in units_check.action["en"]
        rendered_en = render(report, "en")
        rendered_zh = render(report, "zh-Hant")
        assert "Traceback" not in rendered_en
        assert "Traceback" not in rendered_zh


@pytest.mark.parametrize("system", [False, True])
def test_render_special_characters_all_shapes_and_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: bool
) -> None:
    import pwd

    special = 'sp %p$v"q\\w繁體中文𠮷'
    exec_special = "sp %p繁體中文𠮷"
    home_dir = tmp_path / f"home-{special}"
    cfg_dir = tmp_path / f"cfg-{special}"
    exe_path = tmp_path / f"bin-{exec_special}" / "glm"
    backup_dir = tmp_path / f"backup-{special}"
    unit_dir = tmp_path / "units"

    real_pw = pwd.getpwuid(os.getuid())
    fake_pw = pwd.struct_passwd(
        (
            real_pw.pw_name,
            real_pw.pw_passwd,
            real_pw.pw_uid,
            real_pw.pw_gid,
            real_pw.pw_gecos,
            str(home_dir),
            real_pw.pw_shell,
        )
    )
    monkeypatch.setattr("pwd.getpwnam", lambda _name: fake_pw)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", str(exe_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("GLM_MODEL_CACHE", raising=False)
    monkeypatch.delenv("GLM_SPOOL_DIR", raising=False)

    inst = Installation(name="google-lm", system=system, directory=unit_dir, config=cfg_dir)
    single_and_backup = inst.render(backup_dir=backup_dir, keep=9, split=False)
    split_units = inst.render(backup_dir=None, keep=9, split=True)
    all_units = {**single_and_backup, **split_units}

    def exp_arg(raw: str) -> str:
        escaped = (
            raw.replace("%", "%%").replace("$", "$$").replace("\\", "\\\\").replace('"', '\\"')
        )
        return f'"{escaped}"'

    def exp_val(raw: str) -> str:
        escaped = raw.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    expected_default_path = (
        f"{home_dir / '.local/bin'}:{home_dir / '.npm-global/bin'}:/usr/bin:/bin"
    )
    expected_home_line = f"Environment={exp_val(f'HOME={home_dir}')}"
    expected_path_line = f"Environment={exp_val(f'PATH={expected_default_path}')}"
    expected_cfg_line = f"Environment={exp_val(f'GLM_CONFIG_DIR={cfg_dir}')}"

    model_cache = home_dir / ".cache/google-lm/models"
    spool_dir = home_dir / ".cache/google-lm/spool"
    base_writable = " ".join(
        [
            exp_val(str(home_dir)),
            f"-{exp_val(str(cfg_dir))}",
            f"-{exp_val(str(model_cache))}",
            f"-{exp_val(str(spool_dir))}",
        ]
    )
    backup_writable = f"{base_writable} -{exp_val(str(backup_dir))}"

    for unit_name, content in all_units.items():
        assert "EnvironmentFile=" not in content, f"{unit_name} still has EnvironmentFile="
        if unit_name.endswith(".service"):
            assert "# glm reads service.env from GLM_CONFIG_DIR" in content
            lines = content.splitlines()
            assert expected_home_line in lines
            assert expected_path_line in lines
            assert expected_cfg_line in lines
            if system:
                assert f"User={real_pw.pw_name}" in lines
                assert f"Group={real_pw.pw_gid}" in lines
            else:
                assert not any(line.startswith("User=") for line in lines)
                assert not any(line.startswith("Group=") for line in lines)

    assert f"ExecStart={exp_arg(str(exe_path))} up" in all_units["google-lm.service"].splitlines()
    assert f"ReadWritePaths={backup_writable}" in all_units["google-lm.service"].splitlines()
    assert (
        f"ExecStart={exp_arg(str(exe_path))} serve"
        in all_units["google-lm-api.service"].splitlines()
    )
    assert f"ReadWritePaths={base_writable}" in all_units["google-lm-api.service"].splitlines()
    assert (
        f"ExecStart={exp_arg(str(exe_path))} worker"
        in all_units["google-lm-worker.service"].splitlines()
    )
    assert f"ReadWritePaths={base_writable}" in all_units["google-lm-worker.service"].splitlines()

    backup_lines = all_units["google-lm-backup.service"].splitlines()
    assert "Environment=GLM_BACKUP_FILE_ONLY=1" in backup_lines
    assert "UnsetEnvironment=GLM_ARCHIVE_PASSPHRASE" in backup_lines
    assert (
        f"ExecStart={exp_arg(str(exe_path))} archive backup --all "
        f"--dir {exp_arg(str(backup_dir))} --keep 9 --json"
    ) in backup_lines
    assert f"ReadWritePaths={backup_writable} {exp_val(str(backup_dir))}" in backup_lines

    target = "multi-user.target" if system else "default.target"
    for svc in ("google-lm.service", "google-lm-api.service", "google-lm-worker.service"):
        assert f"WantedBy={target}" in all_units[svc].splitlines()


@pytest.mark.parametrize("system", [False, True])
def test_systemd_analyze_verify_special_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: bool
) -> None:
    import pwd

    verify = shutil.which("systemd-analyze")
    if verify is None:
        pytest.skip("systemd-analyze is not on PATH")

    special = 'sp %p$v"q\\w繁體中文𠮷'
    exec_special = "sp %p繁體中文𠮷"
    home_dir = tmp_path / f"home-{special}"
    cfg_dir = tmp_path / f"cfg-{special}"
    backup_dir = tmp_path / f"backup-{special}"
    exe_path = tmp_path / f"bin-{exec_special}" / "glm"
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_text("#!/bin/sh\nexit 0\n")
    exe_path.chmod(0o755)

    real_pw = pwd.getpwuid(os.getuid())
    fake_pw = pwd.struct_passwd(
        (
            real_pw.pw_name,
            real_pw.pw_passwd,
            real_pw.pw_uid,
            real_pw.pw_gid,
            real_pw.pw_gecos,
            str(home_dir),
            real_pw.pw_shell,
        )
    )
    monkeypatch.setattr("pwd.getpwnam", lambda _name: fake_pw)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", str(exe_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("GLM_MODEL_CACHE", raising=False)
    monkeypatch.delenv("GLM_SPOOL_DIR", raising=False)

    unit_dir = tmp_path / ("units-system" if system else "units-user")
    unit_dir.mkdir(parents=True, exist_ok=True)
    inst = Installation(name="google-lm", system=system, directory=unit_dir, config=cfg_dir)
    all_units = {
        **inst.render(backup_dir=backup_dir, keep=7, split=False),
        **inst.render(backup_dir=None, keep=7, split=True),
    }
    for name, content in all_units.items():
        (unit_dir / name).write_text(content)

    paths = [str(unit_dir / name) for name in sorted(all_units)]
    proc = subprocess.run(
        [verify, "verify", "--man=no", *paths],
        capture_output=True,
        text=True,
        timeout=30,
    )
    output_lines = (proc.stdout + proc.stderr).splitlines()
    offending = [line for line in output_lines if any(name in line for name in all_units)]
    assert proc.returncode == 0 and not offending, (
        f"systemd-analyze verify failed (rc={proc.returncode}):\n"
        + "\n".join(offending or output_lines)
    )


def test_service_env_preserves_existing_values_and_refuses_foreign_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, mode=0o700)
    env_file = cfg_dir / "service.env"
    env_file.write_text(
        '# User custom comment\nGLM_OWNER_TOKEN="custom-secret-token"\nGLM_PORT="18521"\n'
    )
    env_file.chmod(0o600)

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    units = inst.render()
    inst.write(
        units,
        {
            "GLM_HOST": "127.0.0.1",
            "GLM_PORT": "18520",
            "GLM_OWNER_TOKEN": "new-generated-token",
        },
    )

    raw = env_file.read_text()
    assert "# User custom comment" in raw
    parsed = environment.read(env_file)
    assert parsed["GLM_OWNER_TOKEN"] == "custom-secret-token"
    assert parsed["GLM_PORT"] == "18521"
    assert parsed["GLM_HOST"] == "127.0.0.1"
    assert (env_file.stat().st_mode & 0o777) == 0o600

    # Foreign unit without MARKER must be refused.
    foreign = unit_dir / "foreign.service"
    foreign.write_text("[Unit]\nDescription=Foreign\n")
    foreign_inst = Installation(name="foreign", system=False, directory=unit_dir, config=cfg_dir)
    with pytest.raises(ValueError, match="Refusing to replace an unmanaged unit"):
        foreign_inst.write(foreign_inst.render(), {})


def test_service_print_writes_nothing_and_system_nonroot_prints_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "uncreated-config"
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))

    res = runner.invoke(
        cli_app,
        [
            "service",
            "install",
            "--print",
            "--host",
            "127.0.0.1",
            "--port",
            "18520",
            "--backup-dir",
            str(tmp_path / "backups"),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "google-lm.service" in res.output
    assert "google-lm-backup.timer" in res.output
    assert "GLM_OWNER_TOKEN=" in res.output
    assert not cfg_dir.exists()

    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    system = Installation(system=True, directory=tmp_path / "units", config=cfg_dir)
    monkeypatch.setattr("glm.ops.service.Installation", lambda *args: system)
    sys_res = runner.invoke(
        cli_app,
        ["service", "install", "--system", "--host", "127.0.0.1", "--port", "18520"],
    )
    assert sys_res.exit_code == 1
    assert "User=" in sys_res.output
    assert '.npm-global/bin:/usr/local/bin:/usr/bin:/bin"' in sys_res.output
    assert "sudo env PATH=/usr/local/bin:/usr/bin:/bin " in sys_res.output
    assert not cfg_dir.exists()


def test_service_uninstall_removes_only_owned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)
    (backup_dir / "urban-20261110T033000Z.glma").write_text("backup-data")

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    units = inst.render(backup_dir=backup_dir)
    inst.write(units, {"GLM_HOST": "127.0.0.1", "GLM_PORT": "18520"})

    unmanaged = unit_dir / "unmanaged.service"
    unmanaged.write_text("[Unit]\nDescription=keep me\n")
    wallet_file = cfg_dir / "wallets" / "urban" / "cwallet.sso"
    wallet_file.parent.mkdir(parents=True)
    wallet_file.write_text("wallet-bytes")

    assert set(inst.owned()) == {
        "google-lm.service",
        "google-lm-backup.service",
        "google-lm-backup.timer",
    }

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        Installation,
        "control",
        lambda self, *args, capture=False: calls.append(args),
    )
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    res = runner.invoke(cli_app, ["service", "uninstall"])
    assert res.exit_code == 0, res.output
    assert inst.owned() == []
    assert not (unit_dir / "google-lm.service").exists()
    assert not (unit_dir / "google-lm-backup.service").exists()
    assert not (unit_dir / "google-lm-backup.timer").exists()
    assert unmanaged.exists()
    assert inst.env_file.exists()
    assert wallet_file.exists()
    assert (backup_dir / "urban-20261110T033000Z.glma").exists()
    assert any(c[0] == "disable" for c in calls)


def test_service_commands_refuse_unowned_units_and_status_propagates_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    unit_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True, mode=0o700)
    (unit_dir / "nginx.service").write_text("[Unit]\nDescription=Foreign nginx\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls_file = tmp_path / "systemctl.calls"
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{calls_file}"\n'
        'if [[ "$*" == *"status"* ]]; then\n'
        '  echo "● google-lm-backup.service - inactive (dead)"\n'
        "  exit 3\n"
        "fi\n"
        "exit 0\n"
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    for subcmd in ("status", "stop", "restart"):
        res = runner.invoke(cli_app, ["service", subcmd, "--name", "nginx"])
        assert res.exit_code == 1, f"{subcmd} should exit 1: {res.output}"
        assert "nginx" in res.output
        assert "Traceback" not in res.output
    assert not calls_file.exists(), "systemctl must never be called for unowned units"

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    inst.write(inst.render(backup_dir=tmp_path / "backups"), {"GLM_HOST": "127.0.0.1"})
    status_res = runner.invoke(cli_app, ["service", "status"])
    captured = capfd.readouterr()
    combined = status_res.output + captured.out + captured.err
    assert status_res.exit_code == 3
    assert "inactive (dead)" in combined
    assert "Traceback" not in combined


def test_service_env_systemd_syntax_import_time_and_test_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Test isolation: conftest sets GLM_CONFIG_DIR to a temporary directory,
    # never ~/.config/google-lm
    real_default = Path.home() / ".config/google-lm"
    assert "GLM_CONFIG_DIR" in os.environ
    assert Path(os.environ["GLM_CONFIG_DIR"]).resolve() != real_default.resolve()

    fake_home = tmp_path / "fake-home"
    real_loc = fake_home / ".config/google-lm"
    real_loc.mkdir(parents=True)
    (real_loc / "service.env").write_text('GLM_LEAKED_FROM_REAL_HOME="leaked"\n')
    monkeypatch.setenv("HOME", str(fake_home))
    environment.load()
    assert "GLM_LEAKED_FROM_REAL_HOME" not in os.environ

    # 2. Importing glm.cli.main must NOT read service.env at import time
    bad_cfg = tmp_path / "bad-cfg"
    bad_cfg.mkdir()
    (bad_cfg / "service.env").write_text("export GLM_PORT=8000\n")
    imp = subprocess.run(
        [sys.executable, "-c", "import glm.cli.main"],
        env={**os.environ, "GLM_CONFIG_DIR": str(bad_cfg)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert imp.returncode == 0, imp.stderr

    # 3. systemd EnvironmentFile= syntax: empty values, unquoted, single/double quoted,
    # # and ; comment lines
    valid_env = tmp_path / "valid.env"
    valid_env.write_text(
        "# Hash comment\n"
        "; Semicolon comment\n"
        "EMPTY_A=\n"
        'EMPTY_B=""\n'
        "EMPTY_C=''\n"
        "UNQUOTED=127.0.0.1:8000\n"
        'DOUBLE="value with spaces"\n'
        "SINGLE='single quoted'\n"
    )
    parsed = environment.read(valid_env)
    assert parsed == {
        "EMPTY_A": "",
        "EMPTY_B": "",
        "EMPTY_C": "",
        "UNQUOTED": "127.0.0.1:8000",
        "DOUBLE": "value with spaces",
        "SINGLE": "single quoted",
    }

    # Existing environment variable wins over service.env
    win_cfg = tmp_path / "win-cfg"
    win_cfg.mkdir()
    (win_cfg / "service.env").write_text('GLM_TEST_PRECEDENCE="from_file"\n')
    monkeypatch.setenv("GLM_CONFIG_DIR", str(win_cfg))
    monkeypatch.setenv("GLM_TEST_PRECEDENCE", "from_env")
    environment.load()
    assert os.environ["GLM_TEST_PRECEDENCE"] == "from_env"

    # 4. Habitual shellisms (export K=v, trailing # comment) exit 2 with service.env:LINE: ...
    # and no traceback
    glm_bin = str(Path(sys.executable).with_name("glm"))
    for line_no, bad_content, expected_hint in (
        (2, '# header\nexport GLM_PORT="8000"\n', "GLM_PORT="),
        (3, '# header\nGLM_HOST="127.0.0.1"\nGLM_PORT=8000 # inline comment\n', "#"),
    ):
        err_cfg = tmp_path / f"err-{line_no}"
        err_cfg.mkdir()
        (err_cfg / "service.env").write_text(bad_content)
        proc = subprocess.run(
            [glm_bin, "version"],
            env={**os.environ, "GLM_CONFIG_DIR": str(err_cfg)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 2, f"Expected exit 2, got {proc.returncode}: {proc.stderr}"
        assert f"service.env:{line_no}:" in proc.stderr
        assert expected_hint in proc.stderr
        assert "Traceback" not in proc.stderr and "Traceback" not in proc.stdout


def test_upgrade_passes_discovered_custom_install_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "custom-install"
    executable = custom / "releases/release-example/bin/python"
    executable.parent.mkdir(parents=True)
    checkout = tmp_path / "checkout"
    (checkout / "deploy").mkdir(parents=True)
    (checkout / "deploy/upgrade.sh").write_text("#!/bin/sh\nexit 0\n")
    (custom / "source").symlink_to(checkout)
    monkeypatch.delenv("GLM_INSTALL_ROOT", raising=False)
    monkeypatch.setattr("glm.ops.service.sys.executable", str(executable))
    seen = {}

    def launch(cmd, **kwargs):
        seen.update(kwargs.get("env", {}))
        return 0

    monkeypatch.setattr("glm.ops.service.subprocess.call", launch)
    result = runner.invoke(cli_app, ["service", "upgrade", "--no-fetch", "HEAD"])
    assert result.exit_code == 0, result.output
    assert seen.get("GLM_INSTALL_ROOT") == str(custom)


def test_service_install_https_public_url_sets_trusted_proxies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )
    monkeypatch.setattr(Installation, "control", lambda self, *args, capture=False: None)

    async def _no_wait(host: str, port: int, seconds: float = 20) -> None:
        return None

    monkeypatch.setattr("glm.ops.service.wait_api", _no_wait)

    res = runner.invoke(
        cli_app,
        [
            "service",
            "install",
            "--host",
            "127.0.0.1",
            "--port",
            "18520",
            "--public-url",
            "https://notebooks.example.com",
        ],
    )
    assert res.exit_code == 0, res.output
    assert (
        "GLM_TRUSTED_PROXIES=127.0.0.1" in res.output
        or 'GLM_TRUSTED_PROXIES="127.0.0.1"' in res.output
    )
    parsed = environment.read(cfg_dir / "service.env")
    assert parsed["GLM_PUBLIC_URL"] == "https://notebooks.example.com"
    assert parsed["GLM_TRUSTED_PROXIES"] == "127.0.0.1"


def _prepare_live_files(
    tmp_path: Path, db_path: Path, port: int
) -> tuple[Path, Path, dict[str, str]]:
    cfg_dir = tmp_path / "config"
    unit_dir = tmp_path / "units"
    backup_dir = tmp_path / "backups"
    cfg_dir.mkdir(parents=True, mode=0o700)
    backup_dir.mkdir(parents=True, mode=0o700)
    db_path.chmod(0o600)

    models_file = cfg_dir / "models.toml"
    models_file.write_text(
        '[profiles.test]\nprovider = "fake"\n\n[defaults]\nchat = "test"\nfast = "test"\n'
    )
    models_file.chmod(0o600)

    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    defaults = {
        "GLM_HOST": "127.0.0.1",
        "GLM_PORT": str(port),
        "GLM_DATABASES_FILE": str(db_path),
        "GLM_MODELS_FILE": str(models_file),
        "GLM_OWNER_TOKEN": "live-systemd-owner-token",
        "GLM_AUTH_DISABLED": "false",
        "GLM_SERVICE_PROCESSES": "2",
        "GLM_BACKUP_DIR": str(backup_dir),
        "GLM_BACKUP_KEEP": "7",
        "GLM_ONNX_MODEL_PATH": os.environ["GLM_ONNX_MODEL_PATH"],
        **{k: v for k, v in os.environ.items() if k.startswith("GLM_SCHEMA_PASSWORD_")},
    }
    units = inst.render(backup_dir=backup_dir, keep=7)
    inst.write(units, defaults)
    return cfg_dir, inst.env_file, units


def _stop_transient_unit(unit_id: str) -> None:
    subprocess.run(
        ["systemctl", "--user", "stop", f"{unit_id}.service"],
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        ["systemctl", "--user", "reset-failed", f"{unit_id}.service"],
        capture_output=True,
        timeout=10,
    )


def _unquote_systemd(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1]
    return val.replace("%%", "%").replace('\\"', '"').replace("\\\\", "\\")


def _confinement_props(service_content: str, extra_writable: Path) -> list[str]:
    props: list[str] = []
    for raw_line in service_content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        key, _, val = line.partition("=")
        if key == "Environment":
            props.extend(["-p", f"{key}={_unquote_systemd(val)}"])
        elif key in {
            "KillMode",
            "TimeoutStopSec",
            "UMask",
            "NoNewPrivileges",
            "ProtectSystem",
            "ProtectHome",
            "PrivateTmp",
            "ProtectKernelTunables",
            "ProtectControlGroups",
            "RestrictSUIDSGID",
            "LockPersonality",
        }:
            props.extend(["-p", f"{key}={val}"])
        elif key == "ReadWritePaths":
            parts = []
            for token in val.split():
                prefix = "-" if token.startswith("-") else ""
                raw_path = token[1:] if prefix else token
                parts.append(f"{prefix}{_unquote_systemd(raw_path)}")
            parts.append(str(extra_writable))
            props.extend(["-p", f"ReadWritePaths={' '.join(parts)}"])
    return props


@pytest.mark.live
@pytest.mark.onnx
async def test_live_transient_systemd_user_unit_confinement(db: Sandbox, tmp_path: Path) -> None:
    async with db.connection() as conn, transaction(conn):
        await models.load(conn, Path(os.environ["GLM_ONNX_MODEL_PATH"]))
        raw = b"# Street Trees\n\nTree canopies cool urban sidewalks by 4 degrees Celsius.\n"
        created = await ingest_service.create(
            conn,
            SourceCreate(
                kind="note",
                title="Street Trees",
                media_type="text/markdown",
                created_by="owner",
            ),
            raw,
        )
        src = created["source"]
    worker = Worker(db.registry)
    while await worker.tick():
        pass
    await worker.drain()

    port = _free_port_in_range()
    _, _, units = _prepare_live_files(tmp_path, db.path, port)
    props = _confinement_props(units["google-lm.service"], tmp_path)
    executable = str(Path(sys.executable).with_name("glm"))
    unit_id = f"glm-w3-deploy-{secrets.token_hex(4)}"

    # Verify CLI runner (claude) availability inside the exact same confinement if installed.
    claude_bin = shutil.which("claude")
    if claude_bin:
        probe_unit = f"{unit_id}-claude"
        probe = await asyncio.create_subprocess_exec(
            "systemd-run",
            "--user",
            "--wait",
            "--pipe",
            "--collect",
            "--unit",
            probe_unit,
            *props,
            claude_bin,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(probe.communicate(), timeout=15)
        assert probe.returncode == 0, f"claude failed in confinement: {err.decode()}"
        assert out.decode().strip() != ""

    start = await asyncio.create_subprocess_exec(
        "systemd-run",
        "--user",
        "--unit",
        unit_id,
        *props,
        executable,
        "up",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, start_err = await asyncio.wait_for(start.communicate(), timeout=15)
    assert start.returncode == 0, f"systemd-run failed: {start_err.decode()}"

    try:
        await wait_api("127.0.0.1", port, seconds=25)
        headers = {"Authorization": "Bearer live-systemd-owner-token"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=15, trust_env=False
        ) as client:
            health = await client.get("/api/v1/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            thread = await client.post("/api/v1/notebooks/test/threads", json={"title": "Test"})
            assert thread.status_code == 201, thread.text
            thread_id = thread.json()["id"]

            async with client.stream(
                "POST",
                f"/api/v1/notebooks/test/threads/{thread_id}/messages",
                json={"content": "How much do tree canopies cool sidewalks?", "stream": True},
            ) as stream:
                assert stream.status_code == 200
                body = (await stream.aread()).decode()
            assert "event: message.completed" in body
            assert str(src["id"]) in body or "delta" in body
    finally:
        _stop_transient_unit(unit_id)


def test_system_mode_resolves_invoking_user_paths_and_verifies_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    real_pw = pwd.getpwuid(os.getuid())
    invoking_home = tmp_path / "home" / real_pw.pw_name
    invoking_home.mkdir(parents=True)
    root_home = tmp_path / "root"
    root_home.mkdir(parents=True)
    unit_dir = tmp_path / "etc_systemd"
    unit_dir.mkdir(parents=True)

    fake_pw = pwd.struct_passwd(
        (
            real_pw.pw_name,
            real_pw.pw_passwd,
            real_pw.pw_uid,
            real_pw.pw_gid,
            real_pw.pw_gecos,
            str(invoking_home),
            real_pw.pw_shell,
        )
    )
    monkeypatch.setenv("HOME", str(root_home))
    monkeypatch.setenv("SUDO_USER", real_pw.pw_name)
    monkeypatch.delenv("GLM_CONFIG_DIR", raising=False)
    monkeypatch.delenv("GLM_DATABASES_FILE", raising=False)
    monkeypatch.delenv("GLM_MODEL_CACHE", raising=False)
    monkeypatch.delenv("GLM_SPOOL_DIR", raising=False)
    monkeypatch.setattr("pwd.getpwnam", lambda name: fake_pw)
    monkeypatch.setattr("os.geteuid", lambda: 0)

    chowned: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(
        "os.chown",
        lambda p, u, g: chowned.append((Path(p), u, g)),
    )
    monkeypatch.setattr(Installation, "control", lambda self, *a, capture=False: None)

    async def _noop_wait_api(host: str, port: int, seconds: float = 30) -> None:
        return None

    monkeypatch.setattr("glm.ops.service.wait_api", _noop_wait_api)

    orig_init = Installation.__post_init__

    def _redirect_unit_dir(self: Installation) -> None:
        if self.directory is None and self.system:
            self.directory = unit_dir
        orig_init(self)

    monkeypatch.setattr(Installation, "__post_init__", _redirect_unit_dir)

    res = runner.invoke(
        cli_app,
        ["service", "install", "--system", "--backup-dir", "~/backups"],
    )
    assert res.exit_code == 0, res.output

    expected_cfg = invoking_home / ".config/google-lm"
    expected_env = expected_cfg / "service.env"
    expected_backup = invoking_home / "backups"
    assert expected_env.is_file()
    env_text = expected_env.read_text()
    assert str(root_home) not in env_text
    assert f'GLM_DATABASES_FILE="{expected_cfg / "databases.toml"}"' in env_text
    assert f'GLM_MODELS_FILE="{expected_cfg / "models.toml"}"' in env_text
    assert f'GLM_BACKUP_DIR="{expected_backup}"' in env_text

    unit_text = (unit_dir / "google-lm.service").read_text()
    backup_unit_text = (unit_dir / "google-lm-backup.service").read_text()
    assert str(root_home) not in unit_text
    assert str(root_home) not in backup_unit_text
    assert f"User={real_pw.pw_name}" in unit_text

    chowned_paths = {p for p, u, g in chowned if (u, g) == (real_pw.pw_uid, real_pw.pw_gid)}
    assert expected_cfg in chowned_paths
    assert expected_env in chowned_paths
    assert expected_backup in chowned_paths
    assert (invoking_home / ".cache/google-lm/models") in chowned_paths
    assert (invoking_home / ".cache/google-lm/spool") in chowned_paths

    # Also render split units and verify all rendered units with systemd-analyze verify
    # when present.
    inst = Installation("google-lm", system=True, directory=unit_dir)
    split_units = inst.render(backup_dir=expected_backup, split=True)
    for name, content in split_units.items():
        assert str(root_home) not in content
        (unit_dir / name).write_text(content)

    analyze = shutil.which("systemd-analyze")
    if analyze:
        unit_files = [
            str(unit_dir / "google-lm.service"),
            str(unit_dir / "google-lm-api.service"),
            str(unit_dir / "google-lm-worker.service"),
            str(unit_dir / "google-lm-backup.service"),
            str(unit_dir / "google-lm-backup.timer"),
        ]
        verify = subprocess.run(
            [analyze, "verify", "--man=no", *unit_files],
            capture_output=True,
            text=True,
            timeout=15,
        )
        verify_lines = (verify.stdout + verify.stderr).splitlines()
        bad_lines = [line for line in verify_lines if any(f in line for f in unit_files)]
        assert verify.returncode == 0 and not bad_lines, (
            f"systemd-analyze verify failed:\n{verify.stdout}\n{verify.stderr}"
        )


def test_timer_ignores_inline_passphrase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GLM_BACKUP_FILE_ONLY", "1")
    monkeypatch.delenv("GLM_ARCHIVE_PASSPHRASE", raising=False)
    (tmp_path / "service.env").write_text('GLM_ARCHIVE_PASSPHRASE="must-not-be-loaded"\n')
    environment.load()
    assert "GLM_ARCHIVE_PASSPHRASE" not in os.environ


def test_service_refresh_preserves_shape_rewrites_only_changed_and_refuses_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glm.ops.service import MARKER

    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    backup_dir = tmp_path / "backups"
    unit_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        Installation,
        "control",
        lambda self, *args, capture=False: calls.append(args),
    )
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    # 1. No units owned -> refuses with exit 1 and never calls systemctl.
    res_none = runner.invoke(cli_app, ["service", "refresh"])
    assert res_none.exit_code == 1
    assert "No google-lm service" in res_none.output
    assert calls == []

    # 2. Single + backup shape: only outdated unit is rewritten; unchanged timer is untouched.
    inst = Installation(name="google-lm", system=False, directory=unit_dir, config=cfg_dir)
    expected = inst.render(backup_dir=backup_dir, keep=12, split=False)
    env_file = cfg_dir / "service.env"
    env_content = (
        f'# Custom comment preserved\nGLM_BACKUP_DIR="{backup_dir}"\nGLM_BACKUP_KEEP="12"\n'
        f'GLM_SESSION_SECRET="{secrets.token_urlsafe(48)}"\n'
    )
    env_file.write_text(env_content)
    env_file.chmod(0o600)
    env_stat_before = env_file.stat()

    (unit_dir / "google-lm.service").write_text(
        expected["google-lm.service"] + '\nEnvironmentFile="/old/service.env"\n'
    )
    (unit_dir / "google-lm-backup.service").write_text(
        expected["google-lm-backup.service"] + '\nEnvironmentFile="/old/service.env"\n'
    )
    (unit_dir / "google-lm-backup.timer").write_text(expected["google-lm-backup.timer"])
    timer_inode_before = (unit_dir / "google-lm-backup.timer").stat().st_ino

    res_refresh = runner.invoke(cli_app, ["service", "refresh"])
    assert res_refresh.exit_code == 0, res_refresh.output
    assert "google-lm.service" in res_refresh.output
    assert "google-lm-backup.service" in res_refresh.output
    assert "google-lm-backup.timer" not in res_refresh.output
    assert calls == [("daemon-reload",)]
    assert (unit_dir / "google-lm.service").read_text() == expected["google-lm.service"]
    assert (unit_dir / "google-lm-backup.service").read_text() == expected[
        "google-lm-backup.service"
    ]
    assert (unit_dir / "google-lm-backup.timer").stat().st_ino == timer_inode_before
    assert not (unit_dir / "google-lm-api.service").exists()
    assert not (unit_dir / "google-lm-worker.service").exists()
    assert env_file.read_text() == env_content
    assert env_file.stat().st_mtime_ns == env_stat_before.st_mtime_ns

    # 3. Second refresh when nothing changed does not run daemon-reload or rewrite files.
    calls.clear()
    svc_inode_before = (unit_dir / "google-lm.service").stat().st_ino
    res_noop = runner.invoke(cli_app, ["service", "refresh"])
    assert res_noop.exit_code == 0, res_noop.output
    assert calls == []
    assert (unit_dir / "google-lm.service").stat().st_ino == svc_inode_before

    # 4. Backup timer owned without GLM_BACKUP_DIR in service.env -> refuses with a message.
    env_file.write_text('GLM_HOST="127.0.0.1"\n')
    res_no_bkp = runner.invoke(cli_app, ["service", "refresh"])
    assert res_no_bkp.exit_code == 1
    assert "GLM_BACKUP_DIR" in res_no_bkp.output
    assert calls == []

    # 5. Owning both single and split shapes -> refuses with a message.
    (unit_dir / "google-lm-api.service").write_text(MARKER + "[Unit]\n")
    res_both = runner.invoke(cli_app, ["service", "refresh"])
    assert res_both.exit_code == 1
    assert "both single and split" in res_both.output
    assert calls == []

    # 6. Split shape without backup timer refreshes only split units.
    for p in unit_dir.iterdir():
        p.unlink()
    split_expected = inst.render(backup_dir=None, split=True)
    (unit_dir / "google-lm-api.service").write_text(MARKER + "# old api\n")
    (unit_dir / "google-lm-worker.service").write_text(split_expected["google-lm-worker.service"])
    worker_inode = (unit_dir / "google-lm-worker.service").stat().st_ino
    res_split = runner.invoke(cli_app, ["service", "refresh"])
    assert res_split.exit_code == 0, res_split.output
    assert "google-lm-api.service" in res_split.output
    assert "google-lm-worker.service" not in res_split.output
    assert (unit_dir / "google-lm-api.service").read_text() == split_expected[
        "google-lm-api.service"
    ]
    assert (unit_dir / "google-lm-worker.service").stat().st_ino == worker_inode
    assert not (unit_dir / "google-lm-backup.timer").exists()
    assert calls == [("daemon-reload",)]


@pytest.mark.parametrize(
    "path", ["", "/private:", "/bin::/usr/bin", "./local", "~/bin", "/bad\tbin"]
)
def test_install_and_reset_reject_unsafe_shell_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    units, config = tmp_path / "units", tmp_path / "config"
    inst = Installation(directory=units, config=config)
    monkeypatch.setattr("glm.ops.service.Installation", lambda *args: inst)
    monkeypatch.setenv("PATH", path)
    for flags in (["--print"], []):
        result = runner.invoke(cli_app, ["service", "install", *flags])
        assert result.exit_code == 1
        assert "shell PATH" in result.output and "--reset-path" not in result.output
        assert "/private" not in result.output
        assert not units.exists() and not config.exists()

    original = inst.render(service_path="/kept/bin")
    inst.write(original, {})
    env_before = inst.env_file.read_bytes()
    result = runner.invoke(cli_app, ["service", "refresh", "--reset-path"])
    assert result.exit_code == 1 and "shell PATH" in result.output
    assert {p.name: p.read_text() for p in units.iterdir()} == original
    assert inst.env_file.read_bytes() == env_before


def test_only_new_paths_deduplicate_exact_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = Installation(directory=tmp_path / "units", config=tmp_path / "config")
    prefix = f"{inst.home}/.local/bin:{inst.home}/.npm-global/bin"
    tail = f"/tools:{prefix}:/tools:/bin:/bin/"
    monkeypatch.setenv("PATH", tail)
    fresh = inst.render()
    assert f'Environment="PATH={prefix}:/tools:/bin:/bin/"' in fresh["google-lm.service"]
    # A legacy path can already contain duplicates. Refresh preserves it byte for byte.
    original = inst.render(service_path=f"{prefix}:{tail}")
    inst.write(original, {})
    assert inst.refresh() == []
    assert inst.render_owned() == original
    assert inst.refresh(reset_path=True) == ["google-lm.service"]
    monkeypatch.setenv("PATH", f"{prefix}:/tools:/bin:/bin/")
    assert inst.refresh(reset_path=True) == []
    assert inst.render_owned() == fresh


@pytest.mark.parametrize("split", [False, True])
def test_owned_path_survives_shell_changes_and_missing_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    units = tmp_path / "units"
    monkeypatch.setenv("HOME", str(tmp_path / "my PATH dir"))
    inst = Installation(directory=units, config=tmp_path / 'quoted " PATH=/other " dir=PATH')
    backup = tmp_path / "backup"
    monkeypatch.setenv("PATH", '/opt/中文 %p "tool"\\$bin:/opt/@KEEP@:/bin')
    original = inst.render(backup_dir=backup, split=split)
    inst.write(original, {"GLM_BACKUP_DIR": str(backup)})
    monkeypatch.setenv("PATH", "/different")
    assert inst.render_owned() == original
    assert inst.refresh() == []
    assert "PATH=" not in original["google-lm-backup.timer"]
    backup_unit = units / "google-lm-backup.service"
    if split:
        (units / "google-lm-worker.service").unlink()
    backup_unit.write_text(
        "".join(line for line in original[backup_unit.name].splitlines(True) if "PATH=" not in line)
    )
    assert inst.render_owned() == original
    assert set(inst.refresh()) == (
        {backup_unit.name, "google-lm-worker.service"} if split else {backup_unit.name}
    )
    assert inst.refresh() == []
    assert {p.name: p.read_text() for p in units.iterdir()} == original

    # A missing PATH everywhere has a stable fallback. A symlink is never a donor or target.
    for name, body in original.items():
        (units / name).write_text("".join(s for s in body.splitlines(True) if "PATH=" not in s))
    backup_unit.unlink()
    other = tmp_path / "foreign"
    other.write_text(original[backup_unit.name])
    backup_unit.symlink_to(other)
    fallback = inst.render_owned()
    assert "/usr/local/bin:/usr/bin:/bin" in fallback[backup_unit.name]
    monkeypatch.setenv("PATH", "/another")
    assert inst.render_owned() == fallback
    with pytest.raises(ValueError, match="unmanaged"):
        inst.refresh()
    assert other.read_text() == original[backup_unit.name]


@pytest.mark.parametrize(
    "line",
    [
        'Environment="PATH=/other"',
        'Environment="PATH=/other%h"',
        'Environment="PATH=/other\\x00"',
        'Environment="PATH=/other',
        'Environment="PATH=/other" "EXTRA=value"',
        'Environment="HOME=/other" "PATH=/other"',
        'Environment="PATH=/other"\nEnvironment="PATH=/other"',
        "Environment=PATH=/other",
        'Environment="PATH="',
        'Environment="PATH=relative:/bin"',
        'Environment="PATH=/other::/bin"',
        'Environment="PATH=/other\tbin"',
    ],
)
def test_refresh_requires_explicit_reset_for_ambiguous_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    units = tmp_path / "units"
    inst = Installation(directory=units, config=tmp_path / "config")
    monkeypatch.setenv("PATH", "/install")
    original = inst.render(split=True)
    inst.write(original, {})
    api = units / "google-lm-api.service"
    before = api.read_text()
    damaged = before.replace(next(s for s in before.splitlines() if "PATH=" in s), line)
    api.write_text(damaged)
    monkeypatch.setenv("PATH", "/reset")
    monkeypatch.setattr("glm.ops.service.Installation", lambda *args: inst)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(inst, "control", lambda *args: calls.append(args))
    result = runner.invoke(cli_app, ["service", "refresh"])
    assert result.exit_code == 1 and "PATH" in result.output and "/other" not in result.output
    assert api.read_text() == damaged and not calls
    reset = ["service", "refresh", "--reset-path"]
    assert runner.invoke(cli_app, [*reset, "--environment-only"]).exit_code != 0
    assert runner.invoke(cli_app, reset).exit_code == 0
    assert calls == [("daemon-reload",)]
    assert inst.render_owned() == inst.render(split=True)
    assert inst.refresh() == []


def test_reinstall_uses_owned_path_and_rejects_invalid_backup_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    units = tmp_path / "units"
    inst = Installation(directory=units, config=tmp_path / "config")
    backup = tmp_path / "backups"
    monkeypatch.setenv("PATH", "/install")
    inst.write(inst.render(), {})
    main_before = (units / "google-lm.service").read_bytes()
    original = inst.render(backup_dir=backup)
    monkeypatch.setattr("glm.ops.service.Installation", lambda *args: inst)
    monkeypatch.setattr(inst, "control", lambda *args: None)

    async def ready(host: str, port: int) -> None:
        return None

    monkeypatch.setattr("glm.ops.service.wait_api", ready)
    loginctl = tmp_path / "loginctl"
    loginctl.write_text("#!/bin/sh\necho yes\n")
    loginctl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    result = runner.invoke(cli_app, ["service", "install"])
    assert result.exit_code == 0
    assert (units / "google-lm.service").read_bytes() == main_before
    # Adding backup also changes ReadWritePaths in the primary service.
    result = runner.invoke(cli_app, ["service", "install", "--backup-dir", str(backup)])
    assert result.exit_code == 0
    assert {p.name: p.read_text() for p in units.iterdir()} == original

    preview = ["service", "install", "--print"]
    result = runner.invoke(cli_app, preview)
    assert result.exit_code == 0
    for body in original.values():
        assert body in result.output
    with inst.env_file.open("a") as env:
        env.write("GLM_BACKUP_KEEP=private-invalid-count\n")
    for command in (preview, ["service", "refresh"]):
        result = runner.invoke(cli_app, command)
        assert result.exit_code == 1 and "GLM_BACKUP_KEEP" in result.output
        assert "private-invalid-count" not in result.output
    assert {p.name: p.read_text() for p in units.iterdir()} == original


def test_reinstall_invalid_path_explains_named_system_reset_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    units = tmp_path / "units"
    inst = Installation("team", True, directory=units, config=tmp_path / "config")
    monkeypatch.setenv("PATH", "/valid")
    original = inst.render()
    original["team.service"] = original["team.service"].replace("/valid", "/private::/bin")
    inst.write(original, {})
    before = inst.env_file.read_bytes()
    monkeypatch.setattr("glm.ops.service.Installation", lambda *args: inst)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    result = runner.invoke(cli_app, ["service", "install", "--system", "--name", "team"])
    assert result.exit_code == 1
    assert "glm service refresh --system --name team --reset-path" in result.output
    assert "/private" not in result.output
    assert {p.name: p.read_text() for p in units.iterdir()} == original
    assert inst.env_file.read_bytes() == before


def test_service_install_refuses_other_split_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit_dir = tmp_path / "units"
    cfg_dir = tmp_path / "config"
    monkeypatch.setenv("GLM_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        Installation,
        "control",
        lambda self, *args, capture=False: calls.append(args),
    )
    monkeypatch.setattr(
        "glm.ops.service.Installation",
        lambda name="google-lm", system=False: Installation(
            name=name, system=system, directory=unit_dir, config=cfg_dir
        ),
    )

    async def _no_wait(host: str, port: int, seconds: float = 20) -> None:
        return None

    monkeypatch.setattr("glm.ops.service.wait_api", _no_wait)

    # Install single shape first.
    res1 = runner.invoke(cli_app, ["service", "install", "--host", "127.0.0.1", "--port", "18520"])
    assert res1.exit_code == 0, res1.output
    assert (unit_dir / "google-lm.service").is_file()

    # Re-running with --split must refuse and tell the operator to run glm service uninstall first.
    calls.clear()
    res_conflict = runner.invoke(
        cli_app, ["service", "install", "--split", "--host", "127.0.0.1", "--port", "18520"]
    )
    assert res_conflict.exit_code == 1
    assert "glm service uninstall" in res_conflict.output
    assert not (unit_dir / "google-lm-api.service").exists()
    assert not (unit_dir / "google-lm-worker.service").exists()
    assert calls == []

    # After uninstalling and installing split shape, re-running without --split also refuses.
    res_uninst = runner.invoke(cli_app, ["service", "uninstall"])
    assert res_uninst.exit_code == 0, res_uninst.output
    res_split = runner.invoke(
        cli_app, ["service", "install", "--split", "--host", "127.0.0.1", "--port", "18520"]
    )
    assert res_split.exit_code == 0, res_split.output
    assert (unit_dir / "google-lm-api.service").is_file()
    assert (unit_dir / "google-lm-worker.service").is_file()

    calls.clear()
    res_conflict2 = runner.invoke(
        cli_app, ["service", "install", "--host", "127.0.0.1", "--port", "18520"]
    )
    assert res_conflict2.exit_code == 1
    assert "glm service uninstall" in res_conflict2.output
    assert not (unit_dir / "google-lm.service").exists()
    assert calls == []


@pytest.mark.parametrize("case", ["missing", "no-newline", "present", "symlink"])
def test_refresh_private_session_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    from glm.ops import service

    config = tmp_path / "config"
    units = tmp_path / "units"
    config.mkdir(mode=0o700)
    units.mkdir()
    monkeypatch.setenv("GLM_CONFIG_DIR", str(config))
    monkeypatch.setenv("GLM_SERVICE_EXECUTABLE", "/bin/true")
    installation = Installation(directory=units, config=config)
    monkeypatch.setattr(service, "Installation", lambda *_args: installation)
    monkeypatch.setattr(installation, "control", lambda *_args: pytest.fail("unexpected reload"))
    for name, body in installation.render().items():
        (units / name).write_text(body)

    path = installation.env_file
    original = b'# GLM_SESSION_SECRET=comment\r\n\r\nGLM_HOST = "127.0.0.1"  '
    if case != "no-newline":
        original += b"\r\n"
    existing = secrets.token_urlsafe(48)
    if case == "present":
        original += f'GLM_SESSION_SECRET="{existing}"\n'.encode()
    if case == "symlink":
        path.symlink_to(tmp_path / "elsewhere")
    path.write_bytes(original)
    path.chmod(0o600)
    before = path.stat()
    result = runner.invoke(cli_app, ["service", "refresh"])
    if case == "symlink":
        assert result.exit_code == 1 and "symlink" in result.output
        assert path.is_symlink() and path.read_bytes() == original
        return
    assert result.exit_code == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes().startswith(original)
    saved = environment.read(path).get("GLM_SESSION_SECRET", "")
    valid = len(saved) == 64 and (saved == existing) == (case == "present")
    assert valid
    if case == "present":
        assert path.read_bytes() == original
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        assert path.stat().st_ino == before.st_ino
        assert "GLM_SESSION_SECRET" not in result.output
    else:
        assert path.stat().st_ino != before.st_ino
        assert result.output.count("GLM_SESSION_SECRET") == 1
    snapshot = path.stat()
    again = runner.invoke(cli_app, ["service", "refresh"])
    assert again.exit_code == 0 and "GLM_SESSION_SECRET" not in again.output
    assert path.stat().st_ino == snapshot.st_ino
    assert path.stat().st_mtime_ns == snapshot.st_mtime_ns
    hidden = saved not in result.output + again.output + caplog.text
    assert hidden
