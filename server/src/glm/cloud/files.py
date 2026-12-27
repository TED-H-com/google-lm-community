"""Private credentials and thin wallets; crash-safe replacements, never archive extraction."""

import fcntl
import io
import os
import re
import secrets
import stat
import string
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from glm.cloud.models import CloudError


def validate_slug(slug: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", slug):
        raise CloudError(
            "Slug must start with a lowercase letter and contain 1..63 a-z, 0-9, _ or -"
        )


def password() -> str:
    # 30 ASCII characters, always upper/lower/digit; no quotes or username substring.
    while True:
        value = "Aq7" + "".join(
            secrets.choice(string.ascii_letters + string.digits) for _ in range(27)
        )
        if "admin" not in value.lower() and "glmapp" not in value.lower():
            return value


def private_dir(path: Path) -> None:
    if path.is_symlink():
        raise CloudError("Credential directory must not be a symbolic link")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def atomic_private(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise CloudError("Credential file must not be a symbolic link")
    fd, temporary = tempfile.mkstemp(prefix=".glm-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class PrivateFiles:
    def __init__(self, root: Path, slug: str) -> None:
        validate_slug(slug)
        self.root = root.expanduser().absolute()
        self.slug = slug
        self.secrets = self.root / "secrets" / slug
        self.wallet = self.root / "wallets" / slug

    @contextmanager
    def lock(self) -> Iterator[None]:
        for path in (self.root, self.root / "locks"):
            private_dir(path)
        fd = os.open(
            self.root / "locks" / f"{self.slug}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CloudError("Another lifecycle command for this slug is running") from None
            yield
        finally:
            os.close(fd)

    def known_passwords(self) -> list[str]:
        values = []
        for name in ("admin_password", "app_password", "wallet_password"):
            try:
                values.append((self.secrets / name).read_text().rstrip("\r\n"))
            except (OSError, UnicodeError):
                pass
        return [value for value in values if value]

    def read_secret(self, name: str) -> str:
        path = self.secrets / name
        if path.is_symlink() or not path.is_file():
            raise CloudError(
                f"Missing private {name} file; recover the original credential before resuming"
            )
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise CloudError(f"Private {name} file requires mode 0600")
        value = path.read_text().rstrip("\r\n")
        if not value:
            raise CloudError(f"Private {name} file is empty")
        return value

    def ensure_secrets(self, *, existing_database: bool, refresh_wallet: bool = False) -> None:
        for path in (self.root, self.root / "secrets", self.secrets):
            private_dir(path)
        # Never invent an admin/app password for a resource that already exists.
        for name in ("admin_password", "app_password", "wallet_password"):
            path = self.secrets / name
            if not path.exists() and not path.is_symlink():
                if existing_database and name != "wallet_password":
                    raise CloudError(
                        f"Missing {name}; restore it before resuming the existing database"
                    )
                if (
                    existing_database
                    and name == "wallet_password"
                    and not refresh_wallet
                    and self.wallet_ready()
                ):
                    raise CloudError(
                        "Missing wallet_password for the existing wallet; restore the password "
                        "or remove the unusable wallet before resuming"
                    )
                atomic_private(path, password().encode())
            self.read_secret(name)

    def wallet_ready(self) -> bool:
        if self.wallet.is_symlink():
            raise CloudError("Wallet directory must not be a symbolic link")
        for name in ("tnsnames.ora", "ewallet.pem"):
            path = self.wallet / name
            if path.is_symlink():
                raise CloudError("Wallet file must not be a symbolic link")
            if not path.is_file() or path.stat().st_size == 0:
                return False
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise CloudError("Wallet files require mode 0600")
        return True

    def install_wallet(self, data: bytes) -> None:
        if len(data) > 16 * 1024 * 1024:
            raise CloudError("Wallet archive exceeds 16 MiB")
        if not data.startswith(b"PK\x03\x04"):
            raise CloudError("Wallet download is not a zip archive")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names: set[str] = set()
            for entry in archive.infolist():
                path = PurePosixPath(entry.filename)
                mode = entry.external_attr >> 16
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in entry.filename
                    or ":" in entry.filename
                    or entry.filename in names
                    or stat.S_ISLNK(mode)
                    or entry.file_size > 4 * 1024 * 1024
                ):
                    raise CloudError("Unsafe wallet archive entry")
                names.add(entry.filename)
            if not {"tnsnames.ora", "ewallet.pem"} <= names:
                raise CloudError("Wallet archive lacks thin-mode credentials")
            # Validate both before writing either. Re-download after a partial replacement.
            contents = {name: archive.read(name) for name in ("tnsnames.ora", "ewallet.pem")}
            if not all(contents.values()):
                raise CloudError("Wallet archive has empty credentials")
        for path in (self.root, self.root / "wallets", self.wallet):
            private_dir(path)
        # tnsnames is the completion marker. Removing it makes interrupted rotation resumable.
        (self.wallet / "tnsnames.ora").unlink(missing_ok=True)
        for name in ("ewallet.pem", "tnsnames.ora"):
            atomic_private(self.wallet / name, contents[name])

    def remove(self) -> None:
        # Remove only the exact files this tool owns; retain unexpected files for the operator.
        for directory, names in (
            (self.wallet, ("tnsnames.ora", "ewallet.pem")),
            (self.secrets, ("admin_password", "app_password", "wallet_password")),
        ):
            if directory.is_symlink():
                raise CloudError("Refusing to remove a symbolic-link credential directory")
            for name in names:
                (directory / name).unlink(missing_ok=True)
            if directory.exists() and not any(directory.iterdir()):
                directory.rmdir()
