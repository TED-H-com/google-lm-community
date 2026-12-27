"""Exercise the real upgrade shell with disposable releases and stateful systemctl."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from glm.ops.service import MARKER


@pytest.fixture
def upgrade_case(tmp_path: Path, request: pytest.FixtureRequest):
    repo = tmp_path / "checkout"
    deploy = repo / "deploy"
    deploy.mkdir(parents=True)
    script = os.environ.get("GLM_TEST_UPGRADE_SCRIPT")
    source = Path(script) if script else Path(__file__).resolve().parents[3] / "deploy/upgrade.sh"
    shutil.copy2(source, deploy / "upgrade.sh")
    root = tmp_path / getattr(request, "param", "installation")
    old = root / "releases/release-old"
    (old / "bin").mkdir(parents=True)
    root.joinpath("current").symlink_to(old)
    root.joinpath("venv").symlink_to(old)
    home = tmp_path / "home"
    cfg = home / ".config/google-lm"
    cfg.mkdir(parents=True, mode=0o700)
    (cfg / "service.env").write_text(f'GLM_BACKUP_DIR="{home / "backups"}"\n')
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    for suffix in (".service", "-backup.service", "-backup.timer"):
        (units / f"google-lm{suffix}").write_text(f"{MARKER}# old {suffix}\n")
    state = tmp_path / "state"
    state.mkdir()
    for unit in ("google-lm.service", "google-lm-backup.timer"):
        (state / unit).write_text("active")
    events = tmp_path / "events"
    fake = tmp_path / "bin"
    fake.mkdir()
    control = fake / "systemctl"
    control.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\nfrom pathlib import Path\n"
        "args=[a for a in sys.argv[1:] if not a.startswith('--')]\n"
        "cmd,*units=args\ns=Path(os.environ['TEST_STATE'])\n"
        "state_query=cmd=='show' and '--property=InvocationID' not in sys.argv\n"
        "event=['state',units[-1]] if state_query else args\n"
        "with open(os.environ['TEST_EVENTS'],'a') as f: f.write(' '.join(event)+'\\n')\n"
        "if state_query or cmd=='is-active':\n"
        " fault=os.environ.get('TEST_FAULT')\n"
        " if units[-1]=='google-lm-backup.timer' and fault in ('bus','empty'):\n"
        "  sys.exit(0 if state_query and fault=='empty' else 1)\n"
        " unit=s/units[-1]\n"
        " active=unit.read_text() if unit.exists() else 'inactive'\n"
        " if cmd=='is-active': sys.exit(0 if active=='active' else 3)\n"
        " print('ActiveState='+active); sys.exit(0)\n"
        "if cmd=='show':\n"
        " u=units[-1]\n"
        " selected=Path(os.environ['GLM_INSTALL_ROOT'],'current').resolve().name\n"
        " if os.environ.get('TEST_FAULT')=='worker-restart' and selected!='release-old':\n"
        "  if (s/'observed').exists(): selected+='-restarted'\n"
        "  (s/'observed').touch()\n"
        " if (s/u).exists():\n"
        "  print('ActiveState=active\\nSubState=running\\nInvocationID='+selected)\n"
        " else: print('ActiveState=inactive\\nSubState=dead\\nInvocationID=')\n"
        " sys.exit(0)\n"
        "if cmd=='reset-failed':\n"
        " for u in units: (s/(u+'.rate-limited')).unlink(missing_ok=True)\n"
        "if cmd in ('start','restart') and os.environ.get('TEST_FAULT')=='start-limit':\n"
        " selected=Path(os.environ['GLM_INSTALL_ROOT'],'current').resolve().name\n"
        " for u in units:\n"
        "  if not u.endswith('.service'): continue\n"
        "  marker=s/(u+'.rate-limited')\n"
        "  if selected!='release-old': marker.touch()\n"
        "  if marker.exists(): sys.exit(1)\n"
        "if cmd in ('start','restart') and os.environ.get('TEST_FAULT')=='restart':\n"
        " if Path(os.environ['GLM_INSTALL_ROOT'],'current').resolve().name!='release-old':\n"
        "  sys.exit(1)\n"
        "if cmd=='restart' and os.environ.get('TEST_RECOVERY_SIGNAL'):\n"
        " if Path(os.environ['GLM_INSTALL_ROOT'],'current').resolve().name=='release-old':\n"
        "  import signal\n"
        "  (s/'sent').touch()\n"
        "  os.killpg(os.getpgrp(),getattr(signal,os.environ['TEST_RECOVERY_SIGNAL']))\n"
        "for u in units:\n"
        " if cmd=='stop': (s/u).unlink(missing_ok=True)\n"
        " elif cmd in ('start','restart'): (s/u).write_text('active')\n"
    )
    control.chmod(0o755)
    glm = old / "bin/glm"
    glm.write_text(
        f"#!{sys.executable}\n"
        "import os,sys,subprocess\nfrom pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "if args[:2]==['db','migrate']:\n"
        " with open(os.environ['TEST_EVENTS'],'a') as f:\n"
        "  active=Path(os.environ['TEST_STATE'],'google-lm.service').exists()\n"
        "  f.write('migrate '+str(active)+'\\n')\n"
        " if os.environ.get('TEST_FAULT')=='migration':\n"
        "  print('test: failed: checksum mismatch'); sys.exit(1)\n"
        " print('test: up to date\\nsleeping: unreachable: stopped')\n"
        "elif args[:2]==['service','refresh']:\n"
        " with open(os.environ['TEST_EVENTS'],'a') as f: f.write('refresh\\n')\n"
        " from glm.ops.service import refresh\n"
        " refresh(system='--system' in args, name='google-lm',\n"
        "         environment_only='--environment-only' in args)\n"
        " if os.environ.get('TEST_FAULT')=='refresh': sys.exit(1)\n"
        "elif args[:1]==['service']:\n"
        " sys.exit(subprocess.call(['systemctl','--user',args[1],'google-lm.service']))\n"
        "elif args==['doctor']:\n"
        " if os.environ.get('TEST_HELPER'):\n"
        "  child=subprocess.Popen(['sleep','60'],close_fds=False,stdin=subprocess.DEVNULL,\n"
        "                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "  Path(os.environ['TEST_HELPER']).write_text(str(child.pid))\n"
        " print(os.environ.get('TEST_DOCTOR', 'FAILURE models.config: no signed-in runner'))\n"
        " sys.exit(int(os.environ.get('TEST_DOCTOR_RC','1')))\n"
    )
    glm.chmod(0o755)
    # Python inspection uses real Installation; only health waiting is replaced.
    python = old / "bin/python"
    python.write_text(
        f"#!{sys.executable}\n"
        "import os,sys,subprocess,time\nfrom pathlib import Path\n"
        "code=sys.stdin.read() if sys.argv[1:2]==['-'] else None\n"
        "if code and 'wait_api' in code:\n"
        " with open(os.environ['TEST_EVENTS'],'a') as f: f.write('health\\n')\n"
        " if os.environ.get('TEST_PAUSE_HEALTH'):\n"
        "  state=Path(os.environ['TEST_STATE'])\n"
        "  state.joinpath('health-ready').touch()\n"
        "  end=time.monotonic()+25\n"
        "  while not state.joinpath('health-release').exists():\n"
        "   if time.monotonic()>=end: sys.exit(2)\n"
        "   time.sleep(0.02)\n"
        " selected=Path(os.environ['GLM_INSTALL_ROOT'],'current').resolve().name\n"
        " if log:=os.environ.get('TEST_HEALTH_LOG'):\n"
        "  from glm.ops import service\n"
        "  async def record(host,port,seconds=None):\n"
        "   with open(log,'a') as f: f.write(f'{selected} {seconds!r}\\n')\n"
        "  service.wait_api=record\n"
        "  sys.argv.pop(0)  # Match python - ARG, where sys.argv[0] is '-'.\n"
        "  exec(code,{})\n"
        " fault=os.environ.get('TEST_FAULT')\n"
        " if fault=='worker-exit' and selected!='release-old':\n"
        "  Path(os.environ['TEST_STATE'],'google-lm-worker.service').unlink(missing_ok=True)\n"
        " bad=fault=='no-api' or (fault=='health' and selected!='release-old')\n"
        " sys.exit(int(bad))\n"
        f"sys.exit(subprocess.run([{sys.executable!r},*sys.argv[1:]],input=code,text=True).returncode)\n"
    )
    python.chmod(0o755)
    installer = deploy / "install.sh"
    installer.write_text(
        "#!/bin/bash\nset -eu\n"
        'new="$GLM_INSTALL_ROOT/releases/release-${TEST_RELEASE_TAG:-new}"\n'
        'mkdir -p "$new/bin"\n'
        'cp "$GLM_INSTALL_ROOT/current/bin/"* "$new/bin/"\n'
        'echo "$new" > "$GLM_STAGE_OUT"\n'
    )
    installer.chmod(0o755)
    # Inject a failure specifically between the two atomic symlink switches, once.
    mv = fake / "mv"
    mv.write_text(
        "#!/bin/bash\n"
        'if [[ "${TEST_FAULT:-}" == flip && "$*" == *venv.new* '
        '&& ! -e "$TEST_STATE/failed" ]]; then\n'
        ' touch "$TEST_STATE/failed"; exit 1\nfi\nexec /bin/mv "$@"\n'
    )
    mv.chmod(0o755)
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "Fixture",
        ],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, timeout=10)
    env = {
        **os.environ,
        "HOME": str(home),
        "GLM_CONFIG_DIR": str(home / ".config/google-lm"),
        "GLM_INSTALL_ROOT": str(root),
        "PATH": f"{fake}:{os.environ['PATH']}",
        "TEST_STATE": str(state),
        "TEST_EVENTS": str(events),
    }
    return deploy / "upgrade.sh", env, root, state, events


@pytest.mark.parametrize("fault", ["", "migration", "flip", "refresh", "restart", "health"])
def test_upgrade_preserves_service_and_backup_state(upgrade_case, fault: str) -> None:
    script, env, root, state, events = upgrade_case
    units_dir = Path(env["HOME"]) / ".config/systemd/user"
    old_unit_bytes = {path.name: path.read_bytes() for path in units_dir.iterdir()}
    result = subprocess.run(
        [str(script), "--no-fetch"],
        env={**env, "TEST_FAULT": fault},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == (1 if fault else 0), result.stdout + result.stderr
    lines = events.read_text().splitlines()
    assert "migrate True" in lines, lines
    assert (state / "google-lm.service").exists(), result.stdout + result.stderr
    assert (state / "google-lm-backup.timer").exists(), lines
    assert not (state / "google-lm-backup.service").exists(), lines
    assert "stop google-lm-backup.timer" in lines, lines
    assert "start google-lm-backup.timer" in lines, lines
    expected = "release-old" if fault else "release-new"
    for link in ("current", "venv"):
        assert (root / link).resolve().name == expected
        assert (root / link / "bin/glm").exists()
    if not fault:
        assert "checks need attention" in result.stdout
        stop_idx = lines.index("stop google-lm.service")
        refresh_idx = lines.index("refresh")
        reload_idx = lines.index("daemon-reload")
        restart_idx = lines.index("restart google-lm.service")
        assert stop_idx < refresh_idx < reload_idx < restart_idx, lines
        for name, before in old_unit_bytes.items():
            assert (units_dir / name).read_bytes() != before
        assert (
            "# glm reads service.env from GLM_CONFIG_DIR"
            in (units_dir / "google-lm.service").read_text()
        )
    else:
        for name, before in old_unit_bytes.items():
            assert (units_dir / name).read_bytes() == before
        if fault in {"refresh", "restart", "health"}:
            assert "refresh" in lines, lines
            refresh_idx = lines.index("refresh")
            assert "daemon-reload" in lines[refresh_idx + 1 :], lines


@pytest.mark.parametrize("valid", [False, True], ids=["legacy-empty-entry", "valid-repeats"])
def test_upgrade_preflights_owned_path(upgrade_case, valid: bool) -> None:
    script, env, root, state, events = upgrade_case
    units = Path(env["HOME"]) / ".config/systemd/user"
    path = "/custom/bin:/usr/bin:/custom/bin" if valid else "/private::/bin"
    for unit in units.glob("*.service"):
        unit.write_text(f'{MARKER}[Service]\nEnvironment="PATH={path}"\n')
    before = {p.name: p.read_bytes() for p in units.iterdir()}
    result = subprocess.run(
        [str(script), "--no-fetch"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == (0 if valid else 1)
    for link in ("current", "venv"):
        assert (root / link).resolve().name == ("release-new" if valid else "release-old")
    assert (state / "google-lm.service").read_text() == "active"
    assert (state / "google-lm-backup.timer").read_text() == "active"
    if valid:
        assert "migrate True" in events.read_text()
        for unit in units.glob("*.service"):
            assert f'Environment="PATH={path}"' in unit.read_text()
    else:
        assert {p.name: p.read_bytes() for p in units.iterdir()} == before
        assert "--reset-path" in result.stderr and "/private" not in result.stdout + result.stderr
        assert "before any migration or service changes" in result.stderr
        assert "To roll back code" not in result.stderr
        assert not (root / "releases/release-new").exists()
        # Even recovery after refresh is too late. No migration, stop or link switch.
        assert not events.exists() or not events.read_text()


def test_system_upgrade_stages_as_invoking_account(upgrade_case) -> None:
    import pwd

    script, env, root, state, events = upgrade_case
    fake = Path(env["PATH"].split(":")[0])
    runuser = fake / "runuser"
    runuser.write_text('#!/bin/bash\necho "runuser $*" >> "$TEST_EVENTS"\nshift 3\nexec "$@"\n')
    runuser.chmod(0o755)
    # Simulate ownership changes without requiring root or modifying host accounts.
    chown = fake / "chown"
    chown.write_text('#!/bin/bash\necho "chown $*" >> "$TEST_EVENTS"\n')
    chown.chmod(0o755)
    account = pwd.getpwuid(os.getuid()).pw_name
    result = subprocess.run(
        [str(script), "--system", "--no-fetch"],
        env={**env, "SUDO_USER": account},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = events.read_text().splitlines()
    assert any(f"runuser -u {account} -- " in line for line in lines), lines
    assert (root / "current/bin/glm").exists()


def _upgrade_output(upgrade_case, **options: str) -> str:
    script, env, *_ = upgrade_case
    result = subprocess.run(
        [str(script), "--no-fetch"],
        env={**env, **options},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
    )
    output = result.stdout + result.stderr
    assert result.returncode == (1 if "TEST_FAULT" in options else 0), output
    return output


@pytest.mark.parametrize("removed", [False, True])
def test_rollback_names_only_a_retained_compatible_importer(upgrade_case, removed: bool) -> None:
    _, _, root, *_ = upgrade_case
    new = root / "releases/release-new"
    old = root / "releases/release-old"
    output = (
        _upgrade_output(upgrade_case, TEST_FAULT="health")
        if removed
        else _upgrade_output(upgrade_case)
    )
    assert f"ln -sfn '{old}' '{root}/current' && ln -sfn '{old}' '{root}/venv'" in output
    assert f"Then: '{root}/current/bin/glm' service restart --name 'google-lm'" in output
    assert "needs_migration" in output
    commands = [line.strip() for line in output.splitlines() if " archive import " in line]
    assert all(not cmd.startswith("glm ") for cmd in commands)
    if removed:
        assert not new.exists()
        assert str(new) not in output and not commands
        assert "upgrade again first" in output
    else:
        assert commands == [
            f"'{new}/bin/glm' archive import '<SLUG>-<TIMESTAMP>.glma' --into '<SLUG>' "
            "--replace --yes-replace '<SLUG>' --with-credentials"
        ]


@pytest.mark.parametrize(("value", "seconds"), [(None, 90), ("1", 1), ("00089", 89), ("900", 900)])
def test_upgrade_health_wait_for_activation_and_recovery(
    upgrade_case, value: str | None, seconds: int
) -> None:
    _, env, _, state, _ = upgrade_case
    env.pop("GLM_UPGRADE_HEALTH_SECONDS", None)
    if value is not None:
        env["GLM_UPGRADE_HEALTH_SECONDS"] = value
    log = state / "waits"
    output = _upgrade_output(upgrade_case, TEST_FAULT="health", TEST_HEALTH_LOG=str(log))
    assert "previously active services and backups restored" in output
    assert log.read_text().splitlines() == [f"release-new {seconds}", f"release-old {seconds}"]


def test_recovery_clears_only_owned_service_start_limits(upgrade_case) -> None:
    _, _, root, state, events = upgrade_case
    unrelated = state / "other.service.rate-limited"
    unrelated.touch()
    output = _upgrade_output(upgrade_case, TEST_FAULT="start-limit")
    assert "previously active services and backups restored" in output
    assert (state / "google-lm.service").read_text() == "active"
    assert not (state / "google-lm.service.rate-limited").exists()
    assert unrelated.exists()
    assert (root / "current").resolve().name == "release-old"
    assert (root / "venv").resolve().name == "release-old"
    lines = events.read_text().splitlines()
    assert "reset-failed google-lm.service" in lines
    assert not any(line == "reset-failed" or "other.service" in line for line in lines)


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "90s", "901", "18446744073709551617"])
def test_upgrade_refuses_invalid_health_wait_before_changes(upgrade_case, value: str) -> None:
    script, env, root, state, events = upgrade_case
    result = subprocess.run(
        [str(script), "--no-fetch"],
        env={**env, "GLM_UPGRADE_HEALTH_SECONDS": value},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "GLM_UPGRADE_HEALTH_SECONDS" in result.stderr
    assert not events.exists()
    assert all((root / link).resolve().name == "release-old" for link in ("current", "venv"))
    assert [p.name for p in (root / "releases").iterdir()] == ["release-old"]
    assert (state / "google-lm.service").exists() and (state / "google-lm-backup.timer").exists()


@pytest.mark.parametrize("failure", ["remove", "measure", "format"])
def test_upgrade_completes_after_housekeeping_failure(upgrade_case, failure: str) -> None:
    _, env, root, _, _ = upgrade_case
    obsolete = root / "releases/release-obsolete"
    obsolete.mkdir()
    command = "rm" if failure == "remove" else "python3"
    real = shutil.which(command)
    assert real is not None
    stub = Path(env["PATH"].split(":")[0]) / command
    # Both size helpers read Python from stdin. Only the formatter takes a byte count.
    match = '"$2" =~ ^[0-9]+$' if failure == "format" else '"$2" == "$TEST_OBSOLETE"'
    stub.write_text(
        f'#!/bin/bash\nif [[ {match} ]]; then exit 1; fi\nexec {shlex.quote(real)} "$@"\n'
    )
    stub.chmod(0o755)

    output = _upgrade_output(upgrade_case, TEST_OBSOLETE=str(obsolete))
    warnings = [line for line in output.splitlines() if line.startswith("Warning:")]
    action = "report space freed under" if failure == "format" else failure
    path = obsolete.parent if failure == "format" else obsolete
    assert warnings == [f"Warning: Could not {action} {path}"]
    assert ("Freed " in output) == (failure == "remove")
    assert obsolete.exists() == (failure == "remove")
    assert (root / "current").resolve().name == "release-new"
    assert "FAILURE models.config" in output
    assert "Upgrade complete" in output
    assert f"To roll back code: ln -sfn '{root}/releases/release-old' '{root}/current'" in output


def test_upgrade_summary_keeps_only_failed_and_warning_checks(upgrade_case) -> None:
    # Checks recorded in step 4 of the 16907de upgrade rehearsal.
    first = (
        "FAILURE service.api: Check failed or exceeded its time limit\n"
        "        Check service logs and database connectivity, then run glm doctor again."
    )
    passed = (
        "OK      service.clock_local: Local clock has a plausible date; Oracle checks\n"
        "        measure skew"
    )
    second = (
        "FAILURE research/database.model_present: model_present: missing or invalid\n"
        "        Run `glm db reembed <slug> --embedding oracle_onnx` with a worker; only\n"
        '        if that job fails with "No active embedding set", run `glm db init\n'
        '        <slug> --title "<title>"`'
    )
    warning = (
        "WARNING service.backup: Backups are not set up\n"
        "        Run glm service install --backup-dir <dir>; see docs/BACKUP.md for a\n"
        "        restore drill."
    )
    output = _upgrade_output(upgrade_case, TEST_DOCTOR="\n".join([first, passed, second, warning]))
    assert "measure skew" not in output and "service.clock_local" not in output
    assert "\n".join([first, second, warning]) in output


def test_unmanaged_upgrade_requests_manual_restart(upgrade_case) -> None:
    _, env, root, _, events = upgrade_case
    shutil.rmtree(Path(env["HOME"]) / ".config/systemd/user")
    output = _upgrade_output(upgrade_case)
    assert (root / "current").resolve().name == "release-new"
    assert "Added GLM_SESSION_SECRET" in output
    assert "installed and running" not in output
    assert "links switched" in output and "restart processes started by hand" in output
    assert "restart google-lm.service" not in events.read_text()


def test_overlapping_upgrade_is_busy_until_first_finishes(upgrade_case) -> None:
    script, env, root, state, events = upgrade_case
    cmd = [str(script), "--no-fetch"]
    first = subprocess.Popen(
        cmd,
        env={**env, "TEST_PAUSE_HEALTH": "1", "TEST_RELEASE_TAG": "first"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        give_up = time.monotonic() + 15
        while not (state / "health-ready").exists():
            assert first.poll() is None, first.communicate(timeout=1)
            assert time.monotonic() < give_up, "First upgrade never reached the health barrier"
            time.sleep(0.02)
        before = events.read_bytes()
        staging = sorted((root / "releases").iterdir())
        overlap = subprocess.run(
            [*cmd, "--name", "another-service"],
            env={**env, "TEST_RELEASE_TAG": "second"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert overlap.returncode == 75, (
            f"Busy guard expected; concurrent upgrade returned {overlap.returncode}: "
            f"{overlap.stdout}{overlap.stderr}"
        )
        assert "already running for this installation" in overlap.stderr
        assert events.read_bytes() == before
        assert sorted((root / "releases").iterdir()) == staging
    finally:
        (state / "health-release").touch()
        try:
            first_out, first_err = first.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            first.kill()
            first.communicate(timeout=3)
            raise
    assert first.returncode == 0, first_out + first_err

    for link in ("current", "venv"):
        assert (root / link).resolve().name == "release-first"
        assert os.access(root / link / "bin/glm", os.X_OK)
    assert os.access(root / "releases/release-old/bin/glm", os.X_OK)

    retry = subprocess.run(
        cmd,
        env={**env, "TEST_RELEASE_TAG": "second"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert retry.returncode == 0, retry.stdout + retry.stderr
    for link in ("current", "venv"):
        assert (root / link).resolve().name == "release-second"
        assert os.access(root / link / "bin/glm", os.X_OK)
    assert os.access(root / "releases/release-first/bin/glm", os.X_OK)


@pytest.mark.parametrize(
    ("services", "fault", "health_calls"),
    [
        (("worker",), "no-api", 0),
        (("worker",), "worker-restart", 0),
        (("api",), "", 1),
        (("api", "worker"), "", 1),
        (("api", "worker"), "worker-exit", 2),
    ],
)
def test_upgrade_checks_only_restarted_split_units(
    upgrade_case, services: tuple[str, ...], fault: str, health_calls: int
) -> None:
    script, env, root, state, events = upgrade_case
    units = Path(env["HOME"]) / ".config/systemd/user"
    (units / "google-lm.service").unlink()
    (state / "google-lm.service").unlink()
    for service in ("api", "worker"):
        unit = f"google-lm-{service}.service"
        (units / unit).write_text(f"{MARKER}# old {service}\n")
        if service in services:
            (state / unit).write_text("active")
    old_units = {path.name: path.read_bytes() for path in units.iterdir()}
    result = subprocess.run(
        [str(script), "--no-fetch"],
        env={**env, "TEST_FAULT": fault},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    failed = fault in {"worker-exit", "worker-restart"}
    assert result.returncode == int(failed), result.stdout + result.stderr
    lines = events.read_text().splitlines()
    assert lines.count("health") == health_calls, lines
    for service in ("api", "worker"):
        unit = f"google-lm-{service}.service"
        assert (state / unit).exists() == (service in services), lines
        if service not in services:
            assert not any(
                line.startswith(("start ", "restart ")) and unit in line for line in lines
            )
    assert (state / "google-lm-backup.timer").exists()
    expected = "release-old" if failed else "release-new"
    assert all((root / link).resolve().name == expected for link in ("current", "venv"))
    if failed:
        assert lines.count("show google-lm-worker.service") == 5
        assert "stopped or restarted" in result.stderr
        assert "previously active services and backups restored" in result.stderr
        for name, before in old_units.items():
            assert (units / name).read_bytes() == before


@pytest.mark.parametrize("fault", ["bus", "empty"])
def test_upgrade_refuses_unreadable_unit_state(upgrade_case, fault: str) -> None:
    script, env, root, state, events = upgrade_case
    (root / "source").symlink_to(script.parents[1])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from glm.cli.main import app; app()",
            "service",
            "upgrade",
            "--no-fetch",
        ],
        env={**env, "TEST_FAULT": fault},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "google-lm-backup.timer" in result.stderr
    assert "login session" in result.stderr and "XDG_RUNTIME_DIR" in result.stderr
    assert all(line.startswith("state ") for line in events.read_text().splitlines())
    assert all((root / link).resolve().name == "release-old" for link in ("current", "venv"))
    assert sorted(p.name for p in (root / "releases").iterdir()) == ["release-old"]
    assert (state / "google-lm.service").exists() and (state / "google-lm-backup.timer").exists()


@pytest.mark.parametrize("transient", ["activating", "reloading", "deactivating"])
@pytest.mark.parametrize("recover", [False, True])
def test_upgrade_stops_transitional_units(upgrade_case, transient: str, recover: bool) -> None:
    _, _, root, state, events = upgrade_case
    for unit in ("google-lm.service", "google-lm-backup.timer"):
        (state / unit).write_text(transient)
    output = _upgrade_output(upgrade_case, **({"TEST_FAULT": "health"} if recover else {}))
    lines = events.read_text().splitlines()
    assert lines.index("stop google-lm-backup.timer") < lines.index("migrate True")
    assert lines.index("stop google-lm.service") < lines.index("refresh")
    assert lines.index("restart google-lm.service") < lines.index("start google-lm-backup.timer")
    assert all(
        (state / u).read_text() == "active" for u in ("google-lm.service", "google-lm-backup.timer")
    )
    if recover:
        assert "previously active services and backups restored" in output
        assert lines.count("state google-lm.service") == 2
    assert (root / "current").resolve().name == ("release-old" if recover else "release-new")


def test_upgrade_background_helper_does_not_keep_lock(upgrade_case) -> None:
    _, _, root, state, _ = upgrade_case
    helper = state / "helper.pid"
    try:
        _upgrade_output(upgrade_case, TEST_HELPER=str(helper))
        pid = int(helper.read_text())
        os.kill(pid, 0)
        _upgrade_output(upgrade_case, TEST_RELEASE_TAG="again")
        os.kill(pid, 0)
        assert (root / "current").resolve().name == "release-again"
    finally:
        if helper.exists():
            os.kill(int(helper.read_text()), signal.SIGTERM)


@pytest.mark.parametrize("interrupt", ["SIGHUP", "SIGINT", "SIGTERM", "full"])
def test_recovery_survives_interrupt_or_failed_stderr(upgrade_case, interrupt: str) -> None:
    script, env, root, state, events = upgrade_case
    if interrupt != "full":
        env["TEST_RECOVERY_SIGNAL"] = interrupt
    with open("/dev/full", "wb") as full:
        result = subprocess.run(
            [str(script), "--no-fetch"],
            env={**env, "TEST_FAULT": "health"},
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=full if interrupt == "full" else subprocess.PIPE,
            text=True,
            timeout=30,
        )
    lines = events.read_text().splitlines()
    assert (state / "sent").exists() == (interrupt != "full")
    assert result.returncode == 1, lines
    assert lines.count("health") == 2, lines
    assert lines[-1] == "start google-lm-backup.timer", lines
    assert (state / "google-lm.service").exists() and (state / "google-lm-backup.timer").exists()
    assert all((root / link).resolve().name == "release-old" for link in ("current", "venv"))
    assert not (root / "releases/release-new").exists()


@pytest.mark.parametrize("warning", [False, True])
def test_successful_doctor_summary(upgrade_case, warning: bool) -> None:
    ok = "OK      service.api: healthy\n        API details"
    notice = "WARNING service.backup: missing\n        Set up backups"
    output = _upgrade_output(
        upgrade_case, TEST_DOCTOR=ok + ("\n" + notice if warning else ""), TEST_DOCTOR_RC="0"
    )
    assert "glm doctor exited" not in output
    assert "service.api" not in output and "API details" not in output
    assert ("These checks need attention:" in output) == warning
    assert (notice in output) == warning
    assert "Upgrade complete." in output


@pytest.mark.parametrize("upgrade_case", ["owner's LM $HOME"], indirect=True)
def test_paste_rollback_and_import(upgrade_case, tmp_path: Path) -> None:
    _, env, root, *_ = upgrade_case
    shutil.rmtree(Path(env["HOME"]) / ".config/systemd/user")
    output = _upgrade_output(upgrade_case)
    prefix = "To roll back code: "
    (rollback,) = [
        line.removeprefix(prefix) for line in output.splitlines() if line.startswith(prefix)
    ]
    (restore,) = [line.strip() for line in output.splitlines() if " archive import " in line]
    old = root / "releases/release-old"
    new = root / "releases/release-new"
    assert shlex.split(rollback) == [
        "ln",
        "-sfn",
        str(old),
        str(root / "current"),
        "&&",
        "ln",
        "-sfn",
        str(old),
        str(root / "venv"),
    ]
    assert shlex.split(restore) == [
        str(new / "bin/glm"),
        "archive",
        "import",
        "<SLUG>-<TIMESTAMP>.glma",
        "--into",
        "<SLUG>",
        "--replace",
        "--yes-replace",
        "<SLUG>",
        "--with-credentials",
    ]
    subprocess.run(["bash", "-n", "-c", restore], check=True, timeout=5, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["bash", "-c", rollback], cwd=tmp_path, check=True, timeout=5, stdin=subprocess.DEVNULL
    )
    for link in ("current", "venv"):
        assert (root / link).resolve() == old
        assert not (tmp_path / link).is_symlink()


@pytest.mark.parametrize("system", [False, True])
def test_print_restart_for_active_units(upgrade_case, tmp_path: Path, system: bool) -> None:
    script, env, root, *_ = upgrade_case
    args = [str(script), "--no-fetch"]
    if system:
        # Point --system lookup and refresh at the disposable owned units as well.
        args.append("--system")
        env.pop("SUDO_USER", None)
        (tmp_path / "sitecustomize.py").write_text(
            "from glm.ops.service import Installation\n"
            "from pathlib import Path\n"
            "original = Installation.__post_init__\n"
            "def isolated(self):\n"
            "    self.directory = Path.home() / '.config/systemd/user'\n"
            "    original(self)\n"
            "Installation.__post_init__ = isolated\n"
        )
        env["PYTHONPATH"] = str(tmp_path) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        args, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stderr
    (restart,) = [line[6:] for line in result.stdout.splitlines() if line.startswith("Then: ")]
    assert shlex.split(restart) == [
        *(["sudo"] if system else []),
        str(root / "current/bin/glm"),
        "service",
        "restart",
        *(["--system"] if system else []),
        "--name",
        "google-lm",
    ]
