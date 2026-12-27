"""Locked, atomic registry edits preserving TOML comments and unrelated entries."""

import fcntl
import os
from pathlib import Path
from typing import Any

import tomlkit

from glm.cloud.files import atomic_private
from glm.cloud.models import CloudError
from glm.db.registry import DatabaseConfig


def update(
    path: Path, slug: str, config: DatabaseConfig | None, *, expected: DatabaseConfig | None
) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise CloudError("Registry must not be a symbolic link")
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        document: Any = tomlkit.parse(path.read_text()) if path.exists() else tomlkit.document()
        if "databases" not in document:
            document["databases"] = tomlkit.table()
        entries = document["databases"]
        current = DatabaseConfig.model_validate(entries[slug].unwrap()) if slug in entries else None
        if current != expected:
            raise CloudError("Registry entry changed concurrently; re-run the command")
        if config is None:
            entries.pop(slug, None)
        elif current != config:
            entry = entries[slug] if slug in entries else tomlkit.table()
            values = config.model_dump(exclude_none=True)
            for key in type(config).model_fields:
                value = values.get(key)
                if value is None or value == "":
                    entry.pop(key, None)
                    continue
                if key == "password":
                    if current is None or current.password != config.password:
                        raise CloudError("Cloud registry entries must use credential files")
                    continue
                if key == "cloud":
                    cloud = entry[key] if key in entry else tomlkit.table()
                    if "autostart" not in value:
                        cloud.pop("autostart", None)
                    for field, item in value.items():
                        cloud[field] = item
                    entry[key] = cloud
                else:
                    entry[key] = value
            entries[slug] = entry
        else:
            return
        atomic_private(path, tomlkit.dumps(document).encode())
    finally:
        os.close(fd)
