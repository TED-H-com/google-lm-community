#!/usr/bin/env python3
"""Save and fetch encrypted notebook snapshots via a configured rclone remote or local folder."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from glm.archive.crypto import normalize
from glm.archive.settings import ArchiveSettings
from glm.archive.verify import verify_file

OBJECT = re.compile(r"\d{8}T\d{6}Z-([0-9a-f]{64})\.glma")


class Refused(Exception):
    """Safe to show on stderr."""


def secret(path: Path) -> str:
    with os.fdopen(
        os.open(path.expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise Refused("Use a private passphrase file (0600) / 請使用私有密碼檔 (0600)")
        line = f.readline(8193)
        if len(line) > 8192:
            raise Refused("Passphrase line too long / 密碼過長")
    value = line.decode().rstrip("\r\n")
    normalize(value)
    return value


def folder(value: str) -> str:
    if (
        not value.strip()
        or "\\" in value
        or any(unicodedata.category(c).startswith("C") for c in value)
    ):
        raise Refused("Invalid folder / 資料夾無效")
    if ":" in value:
        remote, _, rest = value.rstrip("/").partition(":")
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", remote)
            or ":" in rest
            or rest.startswith("//")
            or any(part in {"", ".", ".."} for part in rest.lstrip("/").split("/"))
        ):
            raise Refused("Expected REMOTE:folder / 請指定已設定的連線及子資料夾")
        return remote + ":" + rest
    local = Path(value).expanduser().resolve(strict=True)
    if not local.is_dir() or local.parent == local or ":" in str(local):
        raise Refused("Select a dedicated local folder / 請指定專用的本機資料夾")
    return str(local)


def rclone(*args: str, literal: str | None = None, output: BinaryIO | None = None) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GLM_")}
    subprocess.run(
        [
            "rclone",
            "--ask-password=false",
            "--drive-skip-shortcuts",
            "--copy-links=false",
            "--links=false",
            "--retries=1",
            *args,
        ],
        stdin=subprocess.DEVNULL if literal is None else None,
        input=(literal + "\n").encode() if literal else None,
        stdout=output if output is not None else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        env=env,
        timeout=7200,
    )


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(path: Path, password: str) -> None:
    manifest = verify_file(path, password)
    if manifest["encrypted"] is not True or manifest.get("without_credentials") is not True:
        raise Refused(
            "Expected an encrypted archive without credentials / 請使用排除憑證的加密備份"
        )


def read_back(source: str, stage: Path, password: str, limit: int) -> str:
    directory, _, name = source.rpartition("/")
    match = OBJECT.fullmatch(name)
    if not match:
        raise Refused("Expected the snapshot path from save / 請使用 save 回傳的備份路徑")
    # Keep reads to one literal object even if replaced by a folder. Read one extra byte
    # to distinguish an exact fit from a truncated transfer.
    with stage.open("xb") as file:
        rclone(
            "cat",
            "--max-depth=1",
            "--files-from-raw",
            "-",
            "--count",
            str(limit + 1),
            "--max-transfer",
            str(limit + 2),
            "--cutoff-mode=hard",
            "--",
            folder(directory),
            literal=name,
            output=file,
        )
    if (
        not stage.is_file()
        or stage.is_symlink()
        or stage.stat().st_size > limit
        or digest(stage) != match[1]
    ):
        raise Refused("Snapshot digest mismatch / 備份校驗失敗")
    verify(stage, password)
    return match[1]


async def snapshot(slug: str, directory: Path, password: str) -> Path:
    # Only save opens a database. Return the pool before doing any network transfers.
    from glm.archive.backup import backup
    from glm.db.registry import DatabaseRegistry

    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", slug):
        raise Refused("Invalid notebook name / 筆記本識別碼無效")
    registry = DatabaseRegistry()
    try:
        (result,) = await backup(
            registry, [slug], directory, passphrase=password, without_credentials=True
        )
    finally:
        await registry.close()
    if not all(
        result.get(k) is True for k in ("ok", "verified", "without_credentials", "encrypted")
    ):
        raise Refused("Notebook backup failed / 無法建立筆記本備份")
    return Path(result["file"])


def publish(path: Path, target: str, stage: Path, password: str) -> str:
    verify(path, password)
    size = path.stat().st_size
    if size > ArchiveSettings().max_upload_bytes:
        raise Refused("Archive exceeds size limit / 備份超過大小限制")
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + digest(path) + ".glma"
    location = folder(target) + "/" + name
    rclone("copyto", "--immutable", "--", str(path), location)
    read_back(location, stage, password, size)
    return location


def save(slug: str, target: str, password: str) -> str:
    target = folder(target)
    cache = Path.home() / ".cache" / "google-lm-community"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as private:
        directory = Path(private)
        path = asyncio.run(snapshot(slug, directory, password))
        return publish(path, target, directory / "check.glma", password)


def fetch(source: str, dest: Path, password: str) -> str:
    dest = dest.expanduser().absolute()
    if dest.suffix != ".glma" or dest.is_symlink() or dest.exists():
        raise Refused("Choose a new .glma file / 請指定未使用的 .glma 檔名")
    with tempfile.TemporaryDirectory(dir=dest.parent) as private:
        path = Path(private) / "download.glma"
        read_back(source, path, password, ArchiveSettings().max_upload_bytes)
        path.chmod(0o600)
        os.link(path, dest)  # atomic, same filesystem, no replace
    return str(dest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    upload = commands.add_parser("save", help="Save a new encrypted snapshot / 保存加密備份")
    upload.add_argument("notebook")
    upload.add_argument("folder")
    download = commands.add_parser("fetch", help="Fetch and verify without Oracle / 下載並驗證")
    download.add_argument("source")
    download.add_argument("dest", type=Path)
    for command in (upload, download):
        command.add_argument("--passphrase-file", required=True, type=Path)
    args = parser.parse_args()
    try:
        password = secret(args.passphrase_file)
        if args.command == "save":
            result = save(args.notebook, args.folder, password)
        else:
            result = fetch(args.source, args.dest, password)
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        # Driver diagnostics can include sensitive notebook/remote settings.
        print(
            "Check passphrase, archive, storage and rclone / 請檢查密碼、備份、儲存空間和 rclone",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"verified": True, "path": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
