"""Exercise launcher opt-in and worker routing without an extra Oracle suite."""

import json
import os
import select
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from conftest import pytest_configure
from parallel_support import oracle_test_lock
from port_support import ephemeral_ports


@pytest.mark.parametrize("dsns,workers", [(None, None), ("one", None), ("one,two", "2")])
@pytest.mark.parametrize("use_wrapper", [True, False])
def test_launcher_preserves_arguments_and_serial_default(
    tmp_path: Path, dsns: str | None, workers: str | None, use_wrapper: bool
) -> None:
    wrapper = tmp_path / ("pytest-disktmp" if use_wrapper else "uv")
    prefix = "[]" if use_wrapper else "['uv']"
    wrapper.write_text(
        f"#!{sys.executable}\nimport json,sys\nprint(json.dumps({prefix}+sys.argv[1:]))\n"
    )
    wrapper.chmod(0o755)
    for tool in ("bash", "dirname", "mkdir", "mktemp", "rm", "python3"):
        executable = shutil.which(tool)
        assert executable is not None
        (tmp_path / tool).symlink_to(executable)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GLM_")}
    env.update(HOME=str(tmp_path), PATH=str(tmp_path))
    # Test launchers must not source even a present dev.env in the user's home.
    private = tmp_path / ".config/google-lm"
    private.mkdir(parents=True)
    (private / "dev.env").write_text("exit 91\n")
    if dsns is not None:
        env["GLM_TEST_ADMIN_DSNS"] = dsns
    # Arguments with spaces and glob characters must reach pytest as single arguments.
    arguments = [
        "tests/test_store.py",
        "-k",
        "name or other",
        "--override-ini",
        "markers=custom: *",
    ]
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/test.sh"), *arguments],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    argv = json.loads(result.stdout)
    assert argv[:6] == ["uv", "--directory", "server", "run", "pytest", "-q"]
    assert argv[-len(arguments) :] == arguments
    options = argv[6 : -len(arguments)]
    if not use_wrapper:
        assert options.pop(0) == "--basetemp"
        basetemp = Path(options.pop(0))
        assert basetemp.is_relative_to(tmp_path / "agent-work/tmp/pytest")
        assert not basetemp.exists(), "Fallback must clean up the disk basetemp"
    if workers is None:
        assert options == []
    else:
        assert options[:2] == ["-n", workers]
        assert "--max-worker-restart=0" in options


@pytest.mark.parametrize("worker,dsn", [("gw0", "one"), ("gw3", "two")])
def test_worker_routes_admin_and_child_process_environment(
    monkeypatch: pytest.MonkeyPatch, worker: str, dsn: str
) -> None:
    monkeypatch.setenv("GLM_TEST_ADMIN_DSNS", " one , two ")
    monkeypatch.setenv("GLM_TEST_ADMIN_DSN", "controller")
    monkeypatch.setenv("GLM_PORT", "19000")
    config = cast(pytest.Config, SimpleNamespace(workerinput={"workerid": worker}))
    pytest_configure(config)
    assert os.environ["GLM_TEST_ADMIN_DSN"] == dsn
    assert os.environ["GLM_PORT"] == "19000"


def test_controller_keeps_serial_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLM_TEST_ADMIN_DSNS", "one,two")
    monkeypatch.setenv("GLM_TEST_ADMIN_DSN", "controller")
    monkeypatch.setenv("GLM_PORT", "19000")
    pytest_configure(cast(pytest.Config, SimpleNamespace()))
    assert os.environ["GLM_TEST_ADMIN_DSN"] == "controller"
    assert os.environ["GLM_PORT"] == "19000"


def test_ephemeral_ports_are_distinct() -> None:
    ports = ephemeral_ports(4)
    assert len(set(ports)) == 4
    assert all(0 < port <= 65535 for port in ports)


@pytest.mark.parametrize("target", ["production", "glm-oracle-prod", "127.0.0.1:15211/FREEPDB1"])
def test_dev_log_mode_rejects_non_dev_targets(target: str) -> None:
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/oracle-noarchivelog.sh"), target],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "Expected a local dev container" in result.stderr


@pytest.mark.parametrize("exclusive", [False, True])
def test_parallel_lock_preserves_shared_work_and_excludes_timing_cases(
    tmp_path: Path, exclusive: bool
) -> None:
    script = """
import sys
from pathlib import Path
from parallel_support import oracle_test_lock
print('requesting', flush=True)
with oracle_test_lock(Path(sys.argv[1]), exclusive=sys.argv[2] == 'exclusive'):
    print('acquired', flush=True)
"""
    child = None
    try:
        with oracle_test_lock(tmp_path, exclusive=False):
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(tmp_path),
                    "exclusive" if exclusive else "shared",
                ],
                cwd=Path(__file__).parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            assert child.stdout is not None
            assert select.select([child.stdout], [], [], 5)[0], "Child must request the lock"
            assert child.stdout.readline().strip() == b"requesting"
            if exclusive:
                assert not select.select([child.stdout], [], [], 0.1)[0]
            else:
                assert child.communicate(timeout=5) == (b"acquired\n", b"")
                assert child.returncode == 0
        if exclusive:
            assert child.communicate(timeout=5) == (b"acquired\n", b"")
            assert child.returncode == 0
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


@pytest.fixture
def local_oracle():
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "dev/oracle-local.py"
    spec = importlib.util.spec_from_file_location("oracle_local", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "arguments", [[], ["up"], ["up", "0"], ["up", "11"], ["rm", "2"], ["oops"]]
)
def test_pool_rejects_invalid_arguments(tmp_path: Path, arguments: list[str]) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GLM_")}
    env["HOME"] = str(tmp_path)
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/oracle-pool.sh"), *arguments],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "usage:" in result.stderr


def test_single_rejects_non_dev_name(tmp_path: Path) -> None:
    env = dict(os.environ, HOME=str(tmp_path), GLM_ORACLE_CONTAINER="production")
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/oracle-up.sh")],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "Expected a local dev container" in result.stderr


def test_data_directory_requires_matching_owner(local_oracle, tmp_path, monkeypatch):
    monkeypatch.setattr(local_oracle, "owner", lambda *args: None)
    data = tmp_path / "data"
    data.mkdir()
    (data / "precious").write_text("keep")
    with pytest.raises(RuntimeError, match="Refusing nonempty"):
        local_oracle.prepare("glm-oracle-test-1", data)
    assert (data / "precious").read_text() == "keep"
    (data / local_oracle.MARKER).write_text("glm-oracle-test-2\n")
    with pytest.raises(RuntimeError, match="Refusing nonempty"):
        local_oracle.prepare("glm-oracle-test-1", data)
    (data / local_oracle.MARKER).write_text("glm-oracle-test-1\n")
    with pytest.raises(RuntimeError, match="incomplete"):
        local_oracle.prepare("glm-oracle-test-1", data)
    (data / "FREE").mkdir()
    local_oracle.prepare("glm-oracle-test-1", data)


def test_pool_refuses_unlabelled_existing_container(local_oracle, monkeypatch):
    commands = []
    monkeypatch.setattr(local_oracle, "exists", lambda name: True)
    monkeypatch.setattr(local_oracle, "inspect", lambda *args: "<no value>")
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: commands.append(args))
    with pytest.raises(RuntimeError, match="unlabelled"):
        local_oracle.up("glm-oracle-test-1", 15230, None, True)
    assert commands == []


@pytest.mark.parametrize("wrong", ["port", "mount", "image"])
def test_pool_refuses_changed_identity(local_oracle, monkeypatch, wrong):
    def inspect(name, template):
        if ".Config.Labels" in template:
            return "1"
        if ".Config.Image" in template:
            return "other:image" if wrong == "image" else local_oracle.IMAGE
        if "PortBindings" in template:
            return "0.0.0.0:9999" if wrong == "port" else "127.0.0.1:15230"
        if ".Mounts" in template:
            return "/unrelated"
        raise AssertionError(template)

    monkeypatch.setattr(local_oracle, "exists", lambda name: True)
    monkeypatch.setattr(local_oracle, "inspect", inspect)
    with pytest.raises(RuntimeError, match="differs|non-Oracle"):
        local_oracle.up("glm-oracle-test-1", 15230, None, True)


def test_single_refuses_container_bound_to_another_endpoint(local_oracle, monkeypatch):
    commands = []
    ready_calls = []

    def scenario(binding: str, port: int, *, reuse: bool, running: str = "true") -> None:
        commands.clear()
        ready_calls.clear()

        def inspect(name, template):
            if ".Config.Image" in template:
                return local_oracle.IMAGE
            if "PortBindings" in template:
                return binding
            if ".State.Running" in template:
                return running
            raise AssertionError(template)

        monkeypatch.setattr(local_oracle, "inspect", inspect)
        if reuse:
            local_oracle.up("glm-oracle", port, None, False)
            assert ready_calls == ["glm-oracle"]
            assert commands == []
            return
        with pytest.raises(RuntimeError, match=f"not 127.0.0.1:{port}"):
            local_oracle.up("glm-oracle", port, None, False)
        assert commands == [] and ready_calls == []

    monkeypatch.setattr(local_oracle, "exists", lambda name: True)
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: commands.append(args))
    monkeypatch.setattr(local_oracle, "ready", lambda name: ready_calls.append(name))
    scenario("127.0.0.1:15210", 15211, reuse=False)
    scenario("0.0.0.0:15210", 15210, reuse=False)
    scenario("127.0.0.1:15210", 15211, reuse=False, running="false")
    scenario("127.0.0.1:15210", 15210, reuse=True)


# The two templates `up` can hand to `docker inspect`. Indexing `[0]` is Docker's
# Go template: a missing map entry is nil, and indexing that nil errors.
_E16_INDEXED_BINDINGS = (
    '{{with (index (index .HostConfig.PortBindings "1521/tcp") 0)}}{{.HostIp}}:{{.HostPort}}{{end}}'
)
_E16_RANGED_BINDINGS = (
    '{{range $i, $b := (index .HostConfig.PortBindings "1521/tcp")}}'
    "{{if $i}} {{end}}{{$b.HostIp}}:{{$b.HostPort}}{{end}}"
)


def _e16_render_bindings(template: str, bindings: list[dict[str, str]] | None) -> str:
    """Apply Docker's template result for this launcher's port-binding formats."""
    if template == _E16_INDEXED_BINDINGS:
        if not bindings:
            raise RuntimeError("error calling index: index of untyped nil")
        first = bindings[0]
        return f"{first['HostIp']}:{first['HostPort']}"
    if template == _E16_RANGED_BINDINGS:
        if not bindings:
            return ""
        return " ".join(f"{item['HostIp']}:{item['HostPort']}" for item in bindings)
    raise AssertionError(template)


@pytest.fixture
def binding_container(local_oracle) -> Iterator[str]:
    """Exercise real Docker template rendering without starting or touching a user's database."""
    docker = local_oracle.docker
    container = docker(
        "create", "--pull=never", "--publish", "127.0.0.1:15211:1521", local_oracle.IMAGE
    ).stdout.strip()
    try:
        yield container
    finally:
        docker("rm", "-fv", container)


def test_absent_host_binding_is_refused_without_a_template_error(
    local_oracle, monkeypatch, binding_container
):
    """No 1521/tcp host binding is the E16 refusal, not a Go nil-index error."""
    real_docker = local_oracle.docker
    commands: list[tuple[str, ...]] = []

    def docker(*args, **kwargs):
        commands.append(args)
        if args and args[0] in {"start", "create", "rm", "stop", "kill", "run", "restart"}:
            raise AssertionError(args)
        if (
            len(args) >= 4
            and args[0] == "inspect"
            and args[1] == "--format"
            and "PortBindings" in args[2]
        ):
            assert args[3] == binding_container
            template = args[2].replace('"1521/tcp"', '"9999/tcp"')
            return real_docker("inspect", "--format", template, args[3], **kwargs)
        return real_docker(*args, **kwargs)

    def ready(name):
        raise AssertionError(name)

    monkeypatch.setattr(local_oracle, "docker", docker)
    monkeypatch.setattr(local_oracle, "ready", ready)
    with pytest.raises(RuntimeError, match="no host port") as caught:
        local_oracle.up(binding_container, 15210, None, False)
    message = str(caught.value)
    assert binding_container in message
    assert "was not changed" in message
    assert "index of untyped nil" not in message
    assert not any(
        cmd and cmd[0] in {"start", "create", "rm", "stop", "kill", "run", "restart"}
        for cmd in commands
    )


def test_every_host_binding_is_named_when_refused(local_oracle, monkeypatch, binding_container):
    """Every 1521/tcp host binding is named; a second one is not dropped."""
    real_docker = local_oracle.docker
    bindings = [
        {"HostIp": "127.0.0.1", "HostPort": "15210"},
        {"HostIp": "0.0.0.0", "HostPort": "15212"},
    ]
    seen: dict[str, str] = {}

    def docker(*args, **kwargs):
        if args[:2] == ("container", "inspect"):
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if len(args) < 3 or args[0] != "inspect" or args[1] != "--format":
            raise AssertionError(args)
        template = args[2]
        if "PortBindings" in template:
            seen["template"] = template
            text = _e16_render_bindings(template, bindings)
            return SimpleNamespace(stdout=text + "\n", stderr="", returncode=0)
        if ".Config.Image" in template:
            return SimpleNamespace(stdout=local_oracle.IMAGE + "\n", stderr="", returncode=0)
        if ".Config.Labels" in template:
            return SimpleNamespace(stdout="1\n", stderr="", returncode=0)
        raise AssertionError(template)

    def ready(name):
        raise AssertionError(name)

    monkeypatch.setattr(local_oracle, "docker", docker)
    monkeypatch.setattr(local_oracle, "ready", ready)

    def refused(pool: bool) -> str:
        with pytest.raises(RuntimeError) as caught:
            local_oracle.up(binding_container, 15211, None, pool)
        return str(caught.value)

    single = refused(False)
    assert "127.0.0.1:15210" in single
    assert "0.0.0.0:15212" in single
    assert "was not changed" in single
    assert "index of untyped nil" not in single
    pool = refused(True)
    assert "127.0.0.1:15210" in pool and "0.0.0.0:15212" in pool

    # The stand-in must agree with Docker for the actual configured binding
    # and for an absent port key.
    template = seen["template"]
    live = real_docker("inspect", "--format", template, binding_container, check=False)
    one = [{"HostIp": "127.0.0.1", "HostPort": "15211"}]
    try:
        rendered = _e16_render_bindings(template, one)
    except RuntimeError as exc:
        assert live.returncode != 0 and "index of untyped nil" in live.stderr
        assert "index of untyped nil" in str(exc)
    else:
        assert live.returncode == 0 and live.stdout.strip() == rendered
    absent = real_docker(
        "inspect",
        "--format",
        template.replace('"1521/tcp"', '"9999/tcp"'),
        binding_container,
        check=False,
    )
    try:
        empty = _e16_render_bindings(template, None)
    except RuntimeError as exc:
        assert absent.returncode != 0 and "index of untyped nil" in absent.stderr
        assert "index of untyped nil" in str(exc)
    else:
        assert absent.returncode == 0 and absent.stdout.strip() == empty


def test_pool_creation_failure_removes_only_new_owned_container(
    local_oracle, tmp_path, monkeypatch
):
    commands = []
    monkeypatch.setenv("ORACLE_PWD", "not-a-real-secret")
    monkeypatch.setattr(local_oracle, "exists", lambda name: False)
    monkeypatch.setattr(local_oracle, "owner", lambda *args: None)

    def docker(*args, **kwargs):
        commands.append(args)
        return SimpleNamespace(stdout="last startup log lines", stderr="", returncode=0)

    def failed(name):
        raise RuntimeError("configuration failed")

    monkeypatch.setattr(local_oracle, "docker", docker)
    monkeypatch.setattr(local_oracle, "ready", failed)
    directory = tmp_path / "test-1"
    with pytest.raises(RuntimeError, match="configuration failed"):
        local_oracle.up("glm-oracle-test-1", 15230, directory, True)
    create = commands[0]
    assert create[:3] == ("create", "--name", "glm-oracle-test-1")
    assert "ENABLE_ARCHIVELOG=false" in create and "ENABLE_FORCE_LOGGING=false" in create
    assert "not-a-real-secret" not in str(commands)
    assert ("rm", "-fv", "glm-oracle-test-1") in commands
    assert not directory.exists()


def test_pool_reuse_does_not_create_or_restart_ready_container(local_oracle, monkeypatch):
    commands = []

    def inspect(name, template):
        if ".Config.Labels" in template:
            return "1"
        if ".Config.Image" in template:
            return local_oracle.IMAGE
        if "PortBindings" in template:
            return "127.0.0.1:15230"
        if ".Mounts" in template:
            return ""
        if ".State.Running" in template:
            return "true"
        raise AssertionError(template)

    monkeypatch.setattr(local_oracle, "exists", lambda name: True)
    monkeypatch.setattr(local_oracle, "inspect", inspect)
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: commands.append(args))
    monkeypatch.setattr(local_oracle, "ready", lambda name: None)
    local_oracle.up("glm-oracle-test-1", 15230, None, True)
    assert commands == []


@pytest.mark.parametrize("yes", [False, True])
def test_pool_removal_requires_label_and_confirmation(local_oracle, monkeypatch, capsys, yes):
    commands = []
    inspected = []

    def exists(name):
        inspected.append(name)
        return name in {"glm-oracle-test-1", "glm-oracle-test-2"}

    def inspect(name, template):
        if ".Config.Labels" in template:
            return "1" if name.endswith("-1") else ""
        return ""

    monkeypatch.setattr(local_oracle, "exists", exists)
    monkeypatch.setattr(local_oracle, "inspect", inspect)
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: commands.append(args))
    local_oracle.remove_pool(yes)
    assert inspected == [f"glm-oracle-test-{i}" for i in range(1, 11)]
    assert commands == ([("rm", "-fv", "glm-oracle-test-1")] if yes else [])
    output = capsys.readouterr().out
    assert "glm-oracle-test-1" in output
    assert "glm-oracle-test-2" not in output
    if not yes:
        assert "--yes" in output


def test_fsync_probe_removes_temporary_file(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[2] / "dev/fsync-probe.py"),
            str(tmp_path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert "median" in result.stdout and "p90" in result.stdout and "max" in result.stdout
    assert list(tmp_path.iterdir()) == []


def test_pool_main_waits_for_each_instance_before_next(local_oracle, monkeypatch, capsys, tmp_path):
    calls = []
    monkeypatch.setenv("GLM_ORACLE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GLM_ORACLE_POOL_PORT", "15230")
    monkeypatch.setattr(sys, "argv", ["oracle-local.py", "up", "2"])
    monkeypatch.setattr(local_oracle, "up", lambda *args: calls.append(args))
    local_oracle.main()
    assert calls == [
        ("glm-oracle-test-1", 15230, tmp_path / "test-1", True),
        ("glm-oracle-test-2", 15231, tmp_path / "test-2", True),
    ]
    assert capsys.readouterr().out.splitlines() == [
        "export GLM_TEST_ADMIN_DSNS='127.0.0.1:15230/FREEPDB1,127.0.0.1:15231/FREEPDB1'",
        "export GLM_TEST_ADMIN_DSN='127.0.0.1:15230/FREEPDB1'",
    ]


def test_pool_main_stops_after_failed_instance(local_oracle, monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", ["oracle-local.py", "up", "2"])

    def failed(*args):
        calls.append(args)
        raise RuntimeError("creation failed")

    monkeypatch.setattr(local_oracle, "up", failed)
    with pytest.raises(RuntimeError, match="creation failed"):
        local_oracle.main()
    assert len(calls) == 1


def test_pool_removal_refuses_unowned_directory(local_oracle, monkeypatch, tmp_path):
    data = tmp_path / "test-1"
    data.mkdir()
    (data / "keep").write_text("do not delete")
    monkeypatch.setattr(local_oracle, "exists", lambda name: name == "glm-oracle-test-1")
    monkeypatch.setattr(
        local_oracle,
        "inspect",
        lambda name, template: "1" if ".Config.Labels" in template else str(data),
    )
    with pytest.raises(RuntimeError, match="unowned"):
        local_oracle.remove_pool(True)
    assert (data / "keep").read_text() == "do not delete"


@pytest.mark.parametrize("name", ["glm-oracle-test-1", "glm-oracle-test-up"])
def test_log_mode_accepts_test_names_but_refuses_other_images(tmp_path, name):
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\nprintf 'unrelated:image true\\n'\n")
    fake.chmod(0o755)
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/oracle-noarchivelog.sh"), name],
        env=dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"]),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "must be a running official Oracle Free" in result.stderr


def test_oracle_launcher_keeps_caller_overrides(tmp_path: Path) -> None:
    config = tmp_path / ".config/google-lm"
    config.mkdir(parents=True)
    (config / "dev.env").write_text("GLM_ORACLE_PORT=15210\nGLM_ORACLE_DATA_DIR=/default\n")
    fake = tmp_path / "python3"
    fake.write_text(
        f"#!{sys.executable}\nimport os,json\n"
        "print(json.dumps([os.environ['GLM_ORACLE_PORT'], os.environ['GLM_ORACLE_DATA_DIR']]))\n"
    )
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GLM_")}
    env.update(
        HOME=str(tmp_path),
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
        GLM_ORACLE_PORT="15239",
        GLM_ORACLE_DATA_DIR="/caller",
    )
    result = subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "dev/oracle-up.sh")],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert json.loads(result.stdout) == ["15239", "/caller"]


def test_single_default_uses_named_volume_and_creation_flags(local_oracle, monkeypatch):
    calls = []
    monkeypatch.setenv("ORACLE_PWD", "fake")
    monkeypatch.setattr(local_oracle, "exists", lambda name: False)
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(local_oracle, "ready", lambda name: None)
    local_oracle.up("glm-oracle", 15210, None, False)
    assert "glm-oracle-data:/opt/oracle/oradata" in calls[0]
    assert "ENABLE_ARCHIVELOG=false" in calls[0]
    assert "ENABLE_FORCE_LOGGING=false" in calls[0]
    assert calls[1] == ("start", "glm-oracle")


def test_pool_starts_stopped_member(local_oracle, monkeypatch):
    calls = []

    def inspect(name, template):
        if ".Config.Labels" in template:
            return "1"
        if ".Config.Image" in template:
            return local_oracle.IMAGE
        if "PortBindings" in template:
            return "127.0.0.1:15230"
        if ".Mounts" in template:
            return ""
        if ".State.Running" in template:
            return "false"
        raise AssertionError(template)

    monkeypatch.setattr(local_oracle, "exists", lambda name: True)
    monkeypatch.setattr(local_oracle, "inspect", inspect)
    monkeypatch.setattr(local_oracle, "docker", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(local_oracle, "ready", lambda name: None)
    local_oracle.up("glm-oracle-test-1", 15230, None, True)
    assert calls == [("start", "glm-oracle-test-1")]


def test_learn_smoke_report_directory_follows_the_caller(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "dev/learn-smoke.py"
    spec = importlib.util.spec_from_file_location("learn_smoke_report", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = tmp_path / "report"
    monkeypatch.setenv("GLM_LEARN_SMOKE_REPORT_DIR", str(report))
    monkeypatch.delenv("GLM_TEST_ADMIN_DSN", raising=False)
    monkeypatch.setattr(sys, "argv", ["learn-smoke.py", "--report-dir", str(report)])
    original = Path.mkdir

    def mkdir(self, *args, **kwargs):
        if not self.resolve().is_relative_to(tmp_path.resolve()):
            raise PermissionError(13, "Permission denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    with pytest.raises(KeyError, match="GLM_TEST_ADMIN_DSN"):
        asyncio.run(module.main())
    assert report.is_dir()
    monkeypatch.delenv("GLM_LEARN_SMOKE_REPORT_DIR", raising=False)
    monkeypatch.setattr(sys, "argv", ["learn-smoke.py"])
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "someone")
    assert module.report_directory() == (
        tmp_path / "someone" / ".cache" / "google-lm" / "learn-smoke"
    )
