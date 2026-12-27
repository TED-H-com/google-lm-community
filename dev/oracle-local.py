"""Implementation shared by the local Oracle launchers (standard library only)."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

IMAGE = "container-registry.oracle.com/database/free:latest"
LABEL = "com.google-lm.test-pool"
MARKER = ".glm-oracle-owner"
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
ROOT = Path(__file__).resolve().parent.parent


def docker(*args: str, check: bool = True, seconds: int = 30) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [*DOCKER, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=seconds
    )
    if check and result.returncode:
        # Do not echo argv/environment: creation carries credentials through the environment.
        raise RuntimeError(result.stderr.strip() or "Docker command failed")
    return result


def inspect(name: str, template: str) -> str:
    return docker("inspect", "--format", template, name).stdout.strip()


def exists(name: str) -> bool:
    return docker("container", "inspect", name, check=False).returncode == 0


def owner(name: str, directory: Path, uid: str) -> None:
    docker(
        "run",
        "--rm",
        "--name",
        name + "-owner",
        "--user",
        "0",
        "--entrypoint",
        "chown",
        "-v",
        f"{directory}:/mnt",
        IMAGE,
        "-R",
        uid,
        "/mnt",
        seconds=120,
    )


def data_path(directory: str) -> Path:
    path = Path(directory).expanduser()
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink data directory: {path}")
    return path.resolve()


def prepare(name: str, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        marker = directory / MARKER
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != name + "\n":
            raise RuntimeError(f"Refusing nonempty data directory not owned by {name}: {directory}")
        if not (directory / "FREE").is_dir():
            raise RuntimeError(f"Refusing incomplete database directory: {directory}")
    else:
        (directory / MARKER).write_text(name + "\n")
    owner(name, directory, "54321:54321")


def remove_data(name: str, directory: Path) -> None:
    marker = directory / MARKER
    if marker.is_symlink() or not marker.is_file() or marker.read_text() != name + "\n":
        raise RuntimeError(f"Refusing to delete unowned data directory: {directory}")
    owner(name, directory, f"{os.getuid()}:{os.getgid()}")
    shutil.rmtree(directory)
    print(f"Removed {directory}")


def ready(name: str) -> None:
    for _ in range(150):
        if inspect(name, "{{.State.Running}}") != "true":
            raise RuntimeError(f"{name} exited during database creation/startup")
        if inspect(name, "{{if .State.Health}}{{.State.Health.Status}}{{end}}") == "healthy":
            print(f"{name}: Oracle ready", flush=True)
            subprocess.run(
                [str(ROOT / "dev/oracle-noarchivelog.sh"), name],
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=120,
            )
            return
        time.sleep(2)
    raise RuntimeError(f"{name}: Oracle was not ready within 5 minutes")


def up(name: str, port: int, directory: Path | None, pool: bool) -> None:
    created = False
    fresh_data = directory is not None and (not directory.exists() or not any(directory.iterdir()))
    try:
        if exists(name):
            if pool and inspect(name, '{{index .Config.Labels "' + LABEL + '"}}') != "1":
                raise RuntimeError(f"Refusing unlabelled container: {name}")
            image = inspect(name, "{{.Config.Image}}")
            if not re.fullmatch(r"container-registry.oracle.com/database/free[:@].+", image):
                raise RuntimeError(f"Refusing non-Oracle container: {name}")
            binding = inspect(
                name,
                '{{range $i, $b := (index .HostConfig.PortBindings "1521/tcp")}}'
                "{{if $i}} {{end}}{{$b.HostIp}}:{{$b.HostPort}}{{end}}",
            )
            expected = f"127.0.0.1:{port}"
            if binding != expected:
                shown = binding or "no host port"
                if pool:
                    raise RuntimeError(
                        f"{name} is bound to {shown}; port differs; "
                        "remove the pool before changing ports"
                    )
                raise RuntimeError(
                    f"{name} is bound to {shown}, not {expected}; "
                    "the existing container was not changed"
                )
            if directory or pool:
                mounted = inspect(
                    name,
                    "{{range .Mounts}}{{if eq .Destination "
                    '"/opt/oracle/oradata"}}{{.Source}}{{end}}{{end}}',
                )
                if mounted != (str(directory) if directory else "") and (directory or mounted):
                    raise RuntimeError(f"{name}: data directory differs from existing mount")
            if inspect(name, "{{.State.Running}}") != "true":
                docker("start", name)
            print(f"Reusing {name}", flush=True)
        else:
            if not os.environ.get("ORACLE_PWD"):
                raise RuntimeError("Set GLM_ORACLE_PASSWORD (or GLM_TEST_ADMIN_PASSWORD)")
            mount = []
            if directory:
                prepare(name, directory)
                mount = ["-v", f"{directory}:/opt/oracle/oradata"]
            elif not pool:
                mount = ["-v", f"{name}-data:/opt/oracle/oradata"]
            labels = ["--label", f"{LABEL}=1"] if pool else []
            docker(
                "create",
                "--name",
                name,
                "-p",
                f"127.0.0.1:{port}:1521",
                "-e",
                "ORACLE_PWD",
                "-e",
                "ENABLE_ARCHIVELOG=false",
                "-e",
                "ENABLE_FORCE_LOGGING=false",
                *labels,
                *mount,
                IMAGE,
                seconds=180,
            )
            created = True
            docker("start", name)
            print(f"Created {name} on 127.0.0.1:{port}", flush=True)
        ready(name)
    except BaseException:
        if created and pool:
            logs = docker("logs", "--tail", "30", name, check=False)
            print(logs.stdout + logs.stderr, file=sys.stderr)
            docker("rm", "-fv", name)
        if (
            fresh_data
            and directory
            and pool
            and (directory / MARKER).is_file()
            and (directory / MARKER).read_text() == name + "\n"
        ):
            remove_data(name, directory)
        raise


def remove_pool(yes: bool) -> None:
    targets = []
    # Bounded exact-name inspection: never enumerate or select unrelated Docker containers.
    for index in range(1, 11):
        name = f"glm-oracle-test-{index}"
        if exists(name) and inspect(name, '{{index .Config.Labels "' + LABEL + '"}}') == "1":
            directory = inspect(
                name,
                '{{range .Mounts}}{{if and (eq .Type "bind") '
                '(eq .Destination "/opt/oracle/oradata")}}{{.Source}}{{end}}{{end}}',
            )
            path = data_path(directory) if directory else None
            if path and (
                path.name != f"test-{index}"
                or (path / MARKER).is_symlink()
                or not (path / MARKER).is_file()
                or (path / MARKER).read_text() != name + "\n"
            ):
                raise RuntimeError(f"Refusing unowned pool data directory for {name}")
            targets.append((name, path))
    for name, path in targets:
        print(f"Remove {name}" + (f" and {path}" if path else " (container storage)"))
    if not yes:
        print("Pass rm --yes to remove these disposable databases.")
        return
    for name, path in targets:
        docker("rm", "-fv", name)
        if path:
            remove_data(name, path)
    print(f"Removed {len(targets)} pool containers")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("single")
    pool_up = commands.add_parser("up")
    pool_up.add_argument("count", type=int, choices=range(1, 11), metavar="N (1..10)")
    pool_rm = commands.add_parser("rm")
    pool_rm.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if args.command == "rm":
        remove_pool(args.yes)
        return
    pool = args.command == "up"
    port = int(
        os.environ.get(
            "GLM_ORACLE_POOL_PORT" if pool else "GLM_ORACLE_PORT", "15230" if pool else "15210"
        )
    )
    count = args.count if pool else 1
    if not 1 <= port <= 65536 - count:
        parser.error("port range must be within 1..65535")
    base = os.environ.get("GLM_ORACLE_DATA_DIR")
    dsns = []
    for index in range(1, count + 1):
        name = (
            f"glm-oracle-test-{index}"
            if pool
            else os.environ.get("GLM_ORACLE_CONTAINER", "glm-oracle")
        )
        if not re.fullmatch(r"glm-oracle(?:-[0-9]+|-test-up)?", name) and not pool:
            parser.error(
                "Expected a local dev container name (glm-oracle[-N] or glm-oracle-test-up)"
            )
        directory = data_path(str(Path(base) / f"test-{index}") if pool else base) if base else None
        up(name, port + index - 1, directory, pool)
        dsns.append(f"127.0.0.1:{port + index - 1}/FREEPDB1")
    if pool:
        print(f"export GLM_TEST_ADMIN_DSNS='{','.join(dsns)}'")
        print(f"export GLM_TEST_ADMIN_DSN='{dsns[0]}'")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
