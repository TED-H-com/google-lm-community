"""Render and manage only this install's systemd units; preview is side-effect free."""

import asyncio
import fcntl
import os
import pwd
import re
import secrets
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import httpx
import typer

from glm.browser.settings import BrowserSettings
from glm.config import Settings
from glm.ops import environment
from glm.ops.settings import OpsSettings

app = typer.Typer(help="Install and manage a user service (or --system).")
MARKER = "# Managed by google-lm service install; format=1\n"
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
OWNED_SUFFIXES = (
    ".service",
    "-api.service",
    "-worker.service",
    "-backup.service",
    "-backup.timer",
)
ENV_FLAGS = {
    "GLM_HOST": "host",
    "GLM_PORT": "port",
    "GLM_PUBLIC_URL": "public_url",
    "GLM_BACKUP_DIR": "backup_dir",
    "GLM_BACKUP_KEEP": "backup_keep",
}
# service.env can also hold arbitrary model/database credentials. Only known
# non-secret settings may be printed, rather than guessing secrets by key name.
PREVIEW_PUBLIC_KEYS = {
    *ENV_FLAGS,
    "GLM_DATABASES_FILE",
    "GLM_MODELS_FILE",
    "GLM_AUTH_DISABLED",
    "GLM_SERVICE_PROCESSES",
    "GLM_TRUSTED_PROXIES",
}


def unit_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise typer.BadParameter("Use letters, digits, underscore and dash for --name")
    return name


def _check_unit_value(value: str) -> str:
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in value):
        raise ValueError("Unit values must not contain control characters")
    return value


class UnitExecutableError(ValueError):
    """The local command can show the rejected path, but the HTTP report cannot."""


def _check_executable(executable: str) -> str:
    if any(
        c in {"$", '"', "'", "\\"} or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in executable
    ):
        shown = "".join(
            c if (0x20 <= ord(c) < 0x7F or ord(c) > 0x9F) else repr(c)[1:-1] for c in executable
        )
        raise UnitExecutableError(
            f"systemd cannot run an executable from path '{shown}': "
            "glm must be installed under a path without '$', '\"', \"'\", '\\' "
            "or control characters."
        )
    return executable


def quote(value: str) -> str:
    # systemd command expansion is not shell expansion.
    return environment.quote(_check_unit_value(value).replace("%", "%%").replace("$", "$$"))


def quote_value(value: str) -> str:
    # systemd Environment= and ReadWritePaths= expand % specifiers without $ expansion.
    return environment.quote(_check_unit_value(value).replace("%", "%%"))


class UnitPathError(ValueError):
    """The managed files cannot supply one unambiguous tool search path."""


def _validate_path(path: str) -> str:
    if not all(part.startswith("/") for part in path.split(":")):
        raise UnitPathError("PATH must contain only absolute, nonempty directories")
    try:
        return _check_unit_value(path)
    except ValueError:
        raise UnitPathError("Invalid control character in PATH") from None


def _unit_path(name: str, content: str) -> str | None:
    # Accept only the single assignment our templates emit. In particular, never
    # transplant extra assignments, systemd specifiers or C escapes into siblings.
    path = None
    section = ""
    for line in content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped
        if not re.match(r"Environment\s*=", stripped):
            continue
        if stripped.endswith("\\"):
            raise UnitPathError(f"Cannot verify PATH across continued lines in {name}")
        # A quoted HOME or GLM_CONFIG_DIR can itself contain the word PATH.
        # Skip only a single, fully quoted assignment to a different variable.
        assignment = re.fullmatch(
            r"""Environment\s*=\s*(["'])([A-Za-z_][A-Za-z0-9_]*)=(?:\\.|(?!\1)[^\\])*\1""",
            stripped,
        )
        if assignment and assignment[2] != "PATH":
            continue
        if not re.search(r"""(?:[="'\s])PATH(?:\s*=|["'\s]|$)""", stripped):
            continue
        match = re.fullmatch(r'Environment="PATH=(.+)"', line)
        if section != "[Service]" or path is not None or not match:
            raise UnitPathError(f"Invalid or duplicate PATH in {name}")
        path = re.sub(r'\\(["\\])|%%', lambda m: m[1] or "%", match[1])
        if "Environment=" + quote_value(f"PATH={_validate_path(path)}") != line:
            raise UnitPathError(f"Invalid PATH in {name}")
    return path


def _session_secret() -> str:
    secret = BrowserSettings().session_secret
    return secret.get_secret_value() if secret else secrets.token_urlsafe(48)


def _backup_keep(values: dict[str, str]) -> int:
    try:
        keep = int(values.get("GLM_BACKUP_KEEP", "").strip() or "7")
    except ValueError:
        raise ValueError("GLM_BACKUP_KEEP in service.env must be an integer") from None
    if keep < 1:
        raise ValueError("GLM_BACKUP_KEEP in service.env must be at least 1")
    return keep


@dataclass
class Installation:
    name: str = "google-lm"
    system: bool = False
    directory: Path | None = None
    config: Path | None = None

    def __post_init__(self) -> None:
        unit_name(self.name)
        self.account = pwd.getpwnam(
            os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
        )
        self.home = Path(self.account.pw_dir) if self.system else Path.home()
        self.directory = self.directory or (
            Path("/etc/systemd/system") if self.system else self.home / ".config/systemd/user"
        )
        self.config = self.expand(self.config or OpsSettings().config_dir)

    def expand(self, path: Path) -> Path:
        raw = str(path)
        if raw == "~":
            return self.home
        if raw.startswith("~/"):
            return self.home / raw[2:]
        return path.expanduser()

    @property
    def env_file(self) -> Path:
        assert self.config is not None
        return self.config / "service.env"

    def control(self, *args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["systemctl", *([] if self.system else ["--user"]), *args],
            check=True,
            text=True,
            capture_output=capture,
            timeout=45,
        )

    def writable_paths(self, *, backup_dir: Path | None = None) -> list[str]:
        assert self.config is not None
        settings = Settings()
        extra_dirs = [
            self.config,
            self.expand(settings.model_cache),
            self.expand(settings.spool_dir),
        ]
        if backup_dir:
            extra_dirs.append(self.expand(backup_dir))
        tokens = [quote_value(str(self.home))]
        seen = {self.home.resolve() if self.home.exists() else self.home}
        for path in extra_dirs:
            resolved = path.resolve() if path.exists() else path
            if resolved in seen:
                continue
            seen.add(resolved)
            tokens.append(f"-{quote_value(str(path))}")
        return tokens

    def _default_path(self, tail: str) -> str:
        # Only collapse exact repeats in newly constructed paths. Never normalize
        # symlinks, change search order or drop empty entries before validation.
        parts = [
            str(self.home / ".local/bin"),
            str(self.home / ".npm-global/bin"),
            *tail.split(":"),
        ]
        return ":".join(dict.fromkeys(parts))

    def reset_path_command(self) -> str:
        command = "glm service refresh"
        if self.system:
            command = f'sudo env PATH="$PATH" {command} --system'
        if self.name != "google-lm":
            command += f" --name {self.name}"
        return f"{command} --reset-path"

    def installed_path(self, owned: set[str]) -> str:
        assert self.directory is not None
        paths: set[str] = set()
        for name in sorted(owned):
            unit = self.directory / name
            if not name.endswith(".service") or unit.is_symlink():
                continue
            body = unit.read_text()
            if body.startswith(MARKER) and (path := _unit_path(name, body)):
                paths.add(path)
        if len(paths) > 1:
            raise UnitPathError("Conflicting PATH settings in managed service units")
        return next(iter(paths), self._default_path(BASE_PATH))

    def render(
        self,
        *,
        backup_dir: Path | None = None,
        keep: int = 7,
        split: bool = False,
        service_path: str | None = None,
    ) -> dict[str, str]:
        root = Path(__file__).resolve().parent / "templates"
        env_exec = None
        if not os.getenv("GLM_SERVICE_EXECUTABLE") and not self.env_file.is_symlink():
            try:
                env_exec = environment.read(self.env_file).get("GLM_SERVICE_EXECUTABLE")
            except (OSError, ValueError):
                env_exec = None
        executable = _check_executable(
            os.getenv("GLM_SERVICE_EXECUTABLE")
            or env_exec
            or str(Path(sys.executable).with_name("glm"))
        )
        if service_path is None:
            service_path = self._default_path(os.environ.get("PATH", BASE_PATH))
        _validate_path(service_path)
        values = {
            "NAME": self.name,
            "EXEC": quote(executable),
            "HOME": quote_value(f"HOME={self.home}"),
            "PATH": quote_value(f"PATH={service_path}"),
            "CONFIG": quote_value(f"GLM_CONFIG_DIR={self.config}"),
            "USER": f"User={_check_unit_value(self.account.pw_name)}\nGroup={self.account.pw_gid}"
            if self.system
            else "",
            "TARGET": "multi-user.target" if self.system else "default.target",
            "STOP_SECONDS": str(int(Settings().shutdown_grace_seconds) + 10),
            # CLI subscription tools refresh credentials and create state in home.
            "WRITABLE": " ".join(self.writable_paths(backup_dir=backup_dir)),
            "BACKUP_DIR": quote(str(backup_dir)) if backup_dir else "",
            "BACKUP_PATH": quote_value(str(backup_dir)) if backup_dir else "",
            "KEEP": str(keep),
        }
        if split:
            templates = {
                "glm-api.service.in": f"{self.name}-api.service",
                "glm-worker.service.in": f"{self.name}-worker.service",
            }
        else:
            templates = {"glm.service.in": f"{self.name}.service"}
        if backup_dir:
            templates.update(
                {
                    "glm-backup.service.in": f"{self.name}-backup.service",
                    "glm-backup.timer.in": f"{self.name}-backup.timer",
                }
            )
        rendered = {}
        for source, name in templates.items():
            # A literal placeholder in an installed path is data, never another template.
            rendered[name] = re.sub(
                r"@([A-Z_]+)@", lambda m: values[m[1]], (root / source).read_text()
            )
        return rendered

    def write(self, units: dict[str, str], defaults: dict[str, str]) -> None:
        assert self.directory and self.config
        # Refuse collisions before writing anything; never follow a foreign symlink.
        for name in units:
            target = self.directory / name
            if target.is_symlink() or (
                target.exists() and not target.read_text().startswith(MARKER)
            ):
                raise ValueError(f"Refusing to replace an unmanaged unit: {name}")
        self._write_environment(defaults)
        self.directory.mkdir(parents=True, exist_ok=True)
        for name, content in units.items():
            target = self.directory / name
            temporary = target.with_name(name + f".{secrets.token_hex(4)}.tmp")
            try:
                temporary.write_text(content)
                temporary.chmod(0o644)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)

    def _write_environment(self, defaults: dict[str, str], *, existing_only: bool = False) -> bool:
        """Serialize the read and atomic replacement across installs and refreshes."""
        path = self.env_file
        try:
            if existing_only:
                if not path.parent.exists():
                    return False
            else:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Replacing service.env changes its inode. Keep a stable lock beside it.
            lock = path.with_name(".service.env.lock")
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.fchmod(fd, 0o600)
                if self.system and os.geteuid() == 0:
                    os.fchown(fd, self.account.pw_uid, self.account.pw_gid)
                return self._update_environment(defaults, existing_only=existing_only)
            finally:
                os.close(fd)
        except OSError as exc:
            raise ValueError(f"Cannot update {path}: {exc.strerror}") from None

    def _update_environment(self, defaults: dict[str, str], *, existing_only: bool) -> bool:
        path = self.env_file
        if path.is_symlink():
            raise ValueError("Refusing a symlinked service environment file")
        try:
            text = path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            if existing_only:
                return False
            text = ""
        existing: dict[str, str] = {}
        secrets_in_file: list[tuple[int, int]] = []
        for key, value, start, end in environment.assignments(text):
            existing[key] = value
            if key == "GLM_SESSION_SECRET":
                secrets_in_file.append((start, end))

        # The parser uses the last assignment. Keep that exact text if nonempty.
        if existing.get("GLM_SESSION_SECRET"):
            secrets_in_file.pop()
        else:
            existing.pop("GLM_SESSION_SECRET", None)
        additions = {key: value for key, value in defaults.items() if key not in existing}
        if not additions and not secrets_in_file and path.exists():
            if not existing_only:
                path.chmod(0o600)
            return False
        for start, end in reversed(secrets_in_file):
            text = text[:start] + text[end:]
        if additions and text and not text.endswith("\n"):
            text += "\n"
        for key, value in additions.items():
            text += f"{key}={environment.quote(value)}\n"
        temporary = path.with_name(f".service.env.{secrets.token_hex(8)}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as file:
                os.fchmod(fd, 0o600)
                if self.system and os.geteuid() == 0:
                    os.fchown(fd, self.account.pw_uid, self.account.pw_gid)
                file.write(text.encode("utf-8"))
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return "GLM_SESSION_SECRET" in additions

    def refresh_environment(self) -> None:
        if self._write_environment({"GLM_SESSION_SECRET": _session_secret()}, existing_only=True):
            typer.echo("Added GLM_SESSION_SECRET to service.env.")

    def remove(self) -> None:
        assert self.directory
        for suffix in OWNED_SUFFIXES:
            path = self.directory / (self.name + suffix)
            if not path.is_symlink() and path.is_file() and path.read_text().startswith(MARKER):
                path.unlink()

    def owned(self) -> list[str]:
        assert self.directory
        result: list[str] = []
        for suffix in OWNED_SUFFIXES:
            path = self.directory / (self.name + suffix)
            try:
                if path.is_file() and not path.is_symlink() and path.read_text().startswith(MARKER):
                    result.append(self.name + suffix)
            except (OSError, UnicodeDecodeError):
                continue
        return result

    def service_units(self) -> list[str]:
        return [
            u for u in self.owned() if u.endswith(".service") and not u.endswith("-backup.service")
        ]

    def render_owned(self, *, reset_path: bool = False) -> dict[str, str]:
        owned = set(self.owned())
        if not owned:
            raise ValueError(f"No google-lm service named '{self.name}' is installed.")
        has_single = f"{self.name}.service" in owned
        has_split = bool({f"{self.name}-api.service", f"{self.name}-worker.service"} & owned)
        has_backup = bool({f"{self.name}-backup.service", f"{self.name}-backup.timer"} & owned)
        if has_single and has_split:
            raise ValueError(
                f"Service '{self.name}' owns both single and split units; "
                f"run 'glm service uninstall{' --system' if self.system else ''}"
                f"{f' --name {self.name}' if self.name != 'google-lm' else ''}' first."
            )
        backup_dir: Path | None = None
        backup_keep = 7
        if has_backup:
            if self.env_file.is_symlink():
                raise ValueError("Refusing a symlinked service environment file")
            existing_env = environment.read(self.env_file)
            raw_backup_dir = existing_env.get("GLM_BACKUP_DIR", "").strip()
            if not raw_backup_dir:
                raise ValueError(
                    f"Backup timer is installed for '{self.name}', "
                    f"but GLM_BACKUP_DIR is not set in {self.env_file}."
                )
            backup_dir = self.expand(Path(raw_backup_dir)).absolute()
            backup_keep = _backup_keep(existing_env)
        if not has_single and not has_split:
            raise ValueError(f"Service '{self.name}' has no owned service unit.")
        return self.render(
            backup_dir=backup_dir,
            keep=backup_keep,
            split=has_split,
            service_path=None if reset_path else self.installed_path(owned),
        )

    def refresh(self, *, reset_path: bool = False) -> list[str]:
        assert self.directory is not None
        units = self.render_owned(reset_path=reset_path)
        for name in units:
            target = self.directory / name
            if target.is_symlink() or (
                target.exists() and not target.read_text().startswith(MARKER)
            ):
                raise ValueError(f"Refusing to replace an unmanaged unit: {name}")
        self.refresh_environment()
        self.directory.mkdir(parents=True, exist_ok=True)
        changed: list[str] = []
        for name, content in units.items():
            target = self.directory / name
            if target.is_file() and target.read_text() == content:
                continue
            temporary = target.with_name(name + f".{secrets.token_hex(4)}.tmp")
            try:
                temporary.write_text(content)
                temporary.chmod(0o644)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
            changed.append(name)
        return changed


async def wait_api(host: str, port: int, seconds: float = 30) -> None:
    host = "127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host
    if ":" in host:
        host = f"[{host}]"
    deadline = time.monotonic() + seconds
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(f"http://{host}:{port}/api/v1/health")
                if response.status_code == 200 and response.json().get("status") == "ok":
                    return
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.2)
    raise RuntimeError("API did not become ready; inspect glm service logs")


def _print_preview(
    installation: Installation, units: dict[str, str], values: dict[str, str]
) -> None:
    assert installation.directory is not None
    for filename, content in units.items():
        typer.echo(f"# {installation.directory / filename}\n{content}")
    typer.echo(f"# {installation.env_file} (existing values preserved; secrets redacted)")
    existing = environment.read(installation.env_file)
    for key, value in {**values, **existing}.items():
        shown = value if key in PREVIEW_PUBLIC_KEYS else "<redacted>"
        typer.echo(f"{key}={environment.quote(shown)}")
    if "GLM_OWNER_TOKEN" not in existing:
        typer.echo('GLM_OWNER_TOKEN="<generated only on install, unless already configured>"')


def _override_notice(installation: Installation, flags: list[str]) -> None:
    if flags:
        typer.echo(
            f"Existing {installation.env_file} values override flags in the service environment: "
            f"{', '.join(flags)}. Edit service.env to change those values. "
            "Backup unit command-line options remain as rendered."
        )


def _sudo_command(
    *,
    name: str,
    host: str | None,
    port: int | None,
    public_url: str | None,
    backup_dir: Path | None,
    backup_keep: int,
    split: bool,
) -> str:
    exe = os.getenv("GLM_SERVICE_EXECUTABLE") or str(Path(sys.executable).with_name("glm"))
    path_env = f"PATH={os.environ.get('PATH', BASE_PATH)}"
    parts = ["sudo", "env", path_env, exe, "service", "install", "--system"]
    if name != "google-lm":
        parts.extend(["--name", name])
    if host:
        parts.extend(["--host", host])
    if port:
        parts.extend(["--port", str(port)])
    if public_url:
        parts.extend(["--public-url", public_url])
    if backup_dir:
        parts.extend(["--backup-dir", str(backup_dir), "--backup-keep", str(backup_keep)])
    if split:
        parts.append("--split")
    return " ".join(shlex.quote(p) for p in parts)


@app.command()
def install(
    ctx: typer.Context,
    system: bool = False,
    host: str | None = None,
    port: int | None = None,
    public_url: str | None = None,
    name: str = "google-lm",
    print_: Annotated[bool, typer.Option("--print")] = False,
    backup_dir: Path | None = None,
    backup_keep: Annotated[int, typer.Option(min=1)] = 7,
    split: bool = False,
) -> None:
    installation = Installation(name, system)
    assert installation.config and installation.directory
    owned = set(installation.owned())
    has_single = f"{name}.service" in owned
    has_split = bool({f"{name}-api.service", f"{name}-worker.service"} & owned)
    if (split and has_single) or (not split and has_split):
        typer.echo(
            f"Service '{name}' already has {'single' if has_single else 'split'} units installed; "
            f"run 'glm service uninstall{' --system' if system else ''}"
            f"{f' --name {name}' if name != 'google-lm' else ''}' first.",
            err=True,
        )
        raise typer.Exit(1)
    settings = Settings()
    model_cache = installation.expand(settings.model_cache)
    spool_dir = installation.expand(settings.spool_dir)
    values = {
        "GLM_HOST": host or settings.host,
        "GLM_PORT": str(port or settings.port),
        "GLM_DATABASES_FILE": str(installation.expand(settings.databases_file)),
        "GLM_MODELS_FILE": str(installation.config / "models.toml"),
        "GLM_AUTH_DISABLED": "false",
        "GLM_SERVICE_PROCESSES": "2",
    }
    existing_env = environment.read(installation.env_file)
    requested = {
        "GLM_HOST": host,
        "GLM_PORT": str(port) if port is not None else None,
        "GLM_PUBLIC_URL": public_url,
        "GLM_BACKUP_DIR": str(installation.expand(backup_dir).absolute()) if backup_dir else None,
        "GLM_BACKUP_KEEP": str(backup_keep),
    }
    overridden = [
        "--" + parameter.replace("_", "-")
        for key, parameter in ENV_FLAGS.items()
        if (source := ctx.get_parameter_source(parameter)) is not None
        and source.name == "COMMANDLINE"
        and key in existing_env
        and existing_env[key] != requested[key]
    ]
    auto_trusted = False
    if public_url:
        values["GLM_PUBLIC_URL"] = public_url
        if (
            public_url.lower().startswith("https://")
            and not os.environ.get("GLM_TRUSTED_PROXIES")
            and not existing_env.get("GLM_TRUSTED_PROXIES")
        ):
            values["GLM_TRUSTED_PROXIES"] = "127.0.0.1"
            auto_trusted = True
    try:
        if backup_dir:
            backup_dir = installation.expand(backup_dir).absolute()
            values.update(GLM_BACKUP_DIR=str(backup_dir), GLM_BACKUP_KEEP=str(backup_keep))
        elif existing_env.get("GLM_BACKUP_DIR"):
            backup_dir = installation.expand(Path(existing_env["GLM_BACKUP_DIR"]))
            backup_keep = _backup_keep(existing_env)
        units = installation.render(
            backup_dir=backup_dir,
            keep=backup_keep,
            split=split,
            service_path=installation.installed_path(owned) if owned else None,
        )
    except UnitPathError as exc:
        next_step = f"before running {installation.reset_path_command()}" if owned else "and retry"
        typer.echo(f"{exc}. Review your shell PATH {next_step}.", err=True)
        raise typer.Exit(1) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    if print_:
        _override_notice(installation, overridden)
        _print_preview(installation, units, values)
        return
    if system and os.geteuid() != 0:
        _override_notice(installation, overridden)
        _print_preview(installation, units, values)
        cmd = _sudo_command(
            name=name,
            host=host,
            port=port,
            public_url=public_url,
            backup_dir=backup_dir,
            backup_keep=backup_keep,
            split=split,
        )
        typer.echo(f"\nSystem installation requires root. Run:\n  {cmd}")
        raise typer.Exit(1)
    token = settings.owner_token
    values["GLM_OWNER_TOKEN"] = (
        token.get_secret_value() if token is not None else secrets.token_urlsafe(48)
    )
    values["GLM_SESSION_SECRET"] = _session_secret()
    if backup_dir:
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if system:
        model_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        installation.write(units, values)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    _override_notice(installation, overridden)
    if auto_trusted:
        typer.echo(
            'Set GLM_TRUSTED_PROXIES="127.0.0.1" in service.env '
            "(update it if your TLS reverse proxy runs on another host)."
        )
    if system:
        uid, gid = installation.account.pw_uid, installation.account.pw_gid
        for target_path in [
            installation.config,
            installation.env_file,
            model_cache,
            spool_dir,
            *([backup_dir] if backup_dir else []),
        ]:
            os.chown(target_path, uid, gid)
    installation.control("daemon-reload")
    if split:
        installation.control("enable", "--now", f"{name}-api.service", f"{name}-worker.service")
    else:
        installation.control("enable", "--now", f"{name}.service")
    if backup_dir:
        installation.control("enable", "--now", f"{name}-backup.timer")
    actual = environment.read(installation.env_file)
    asyncio.run(wait_api(actual["GLM_HOST"], int(actual["GLM_PORT"])))
    url = actual.get("GLM_PUBLIC_URL") or f"http://{actual['GLM_HOST']}:{actual['GLM_PORT']}"
    typer.echo(f"Application: {url}")
    typer.echo(f"Logs: glm service logs{' --system' if system else ''} --name {name} -f")
    if not system:
        result = subprocess.run(
            ["loginctl", "show-user", installation.account.pw_name, "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        enabled = result.returncode == 0 and result.stdout.strip() == "yes"
        typer.echo(f"Lingering: {'enabled' if enabled else 'disabled or unknown'}")
        if not enabled:
            typer.echo(
                "To start at boot without logging in: sudo loginctl enable-linger "
                f"{installation.account.pw_name}"
            )


@app.command()
def refresh(
    system: bool = False,
    name: str = "google-lm",
    environment_only: Annotated[
        bool, typer.Option(help="Update only an existing service.env.")
    ] = False,
    reset_path: Annotated[
        bool, typer.Option("--reset-path", help="Rebuild unit PATH from the current shell.")
    ] = False,
) -> None:
    installation = Installation(name, system)
    try:
        if environment_only:
            if reset_path:
                raise ValueError("--reset-path cannot be combined with --environment-only")
            installation.refresh_environment()
            return
        changed = installation.refresh(reset_path=reset_path)
    except UnitPathError as exc:
        typer.echo(
            f"{exc}. Review your shell PATH before running {installation.reset_path_command()}.",
            err=True,
        )
        raise typer.Exit(1) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    if changed:
        installation.control("daemon-reload")
        typer.echo(f"Refreshed {', '.join(changed)}")
    else:
        typer.echo(f"No unit files changed for '{name}'.")


@app.command()
def status(system: bool = False, name: str = "google-lm") -> None:
    installation = Installation(name, system)
    units = installation.owned()
    if not units:
        typer.echo(f"No google-lm service named '{name}' is installed.", err=True)
        raise typer.Exit(1)
    proc = subprocess.run(
        ["systemctl", *([] if system else ["--user"]), "status", *units, "--no-pager"],
        text=True,
        timeout=45,
    )
    raise typer.Exit(proc.returncode)


@app.command()
def logs(
    follow: Annotated[bool, typer.Option("--follow", "-f")] = False,
    system: bool = False,
    name: str = "google-lm",
) -> None:
    unit_name(name)
    args = [
        "journalctl",
        *([] if system else ["--user"]),
        "-u",
        f"{name}.service",
        "-u",
        f"{name}-api.service",
        "-u",
        f"{name}-worker.service",
        "-u",
        f"{name}-backup.service",
        *(["-f"] if follow else ["--no-pager", "-n", "100"]),
    ]
    raise typer.Exit(subprocess.call(args))


@app.command()
def restart(system: bool = False, name: str = "google-lm") -> None:
    installation = Installation(name, system)
    services = installation.service_units()
    if not services:
        typer.echo(f"No google-lm service named '{name}' is installed.", err=True)
        raise typer.Exit(1)
    installation.control("restart", *services)


@app.command()
def stop(system: bool = False, name: str = "google-lm") -> None:
    installation = Installation(name, system)
    services = installation.service_units()
    if not services:
        typer.echo(f"No google-lm service named '{name}' is installed.", err=True)
        raise typer.Exit(1)
    installation.control("stop", *services)


@app.command()
def upgrade(
    ref: Annotated[str | None, typer.Argument()] = None,
    system: bool = False,
    name: str = "google-lm",
    no_fetch: Annotated[bool, typer.Option("--no-fetch")] = False,
) -> None:
    installation = Installation(name, system)
    exe_path = Path(sys.executable)
    if os.environ.get("GLM_INSTALL_ROOT"):
        install_root = Path(os.environ["GLM_INSTALL_ROOT"]).expanduser()
    elif len(exe_path.parents) >= 3 and exe_path.parents[2].name == "releases":
        install_root = exe_path.parents[3]
    elif len(exe_path.parents) >= 2 and exe_path.parents[1].name in {"current", "venv"}:
        install_root = exe_path.parents[2]
    else:
        install_root = installation.home / ".local/share/google-lm"
    source_link = install_root / "source"
    if source_link.is_symlink() or source_link.exists():
        checkout = Path(os.readlink(source_link)) if source_link.is_symlink() else source_link
        script = checkout / "deploy/upgrade.sh"
        if not script.is_file():
            typer.echo(
                f"Source checkout at {checkout} is gone. "
                "Clone the repository and run './deploy/upgrade.sh' from the new checkout.",
                err=True,
            )
            raise typer.Exit(1)
    else:
        script = Path(__file__).resolve().parents[4] / "deploy/upgrade.sh"
        if not script.is_file():
            typer.echo(
                "Source checkout is not recorded for this installation. "
                "Run './deploy/upgrade.sh' from a git checkout of google-lm.",
                err=True,
            )
            raise typer.Exit(1)
    cmd = [str(script), "--name", name]
    if system:
        cmd.append("--system")
    if no_fetch:
        cmd.append("--no-fetch")
    if ref:
        cmd.append(ref)
    raise typer.Exit(
        subprocess.call(cmd, env={**os.environ, "GLM_INSTALL_ROOT": str(install_root)})
    )


@app.command()
def uninstall(system: bool = False, name: str = "google-lm") -> None:
    installation = Installation(name, system)
    owned = installation.owned()
    if owned:
        installation.control("disable", "--now", *owned)
        installation.remove()
        installation.control("daemon-reload")
    typer.echo("Owned units removed; configuration, wallets, backups and databases retained.")
