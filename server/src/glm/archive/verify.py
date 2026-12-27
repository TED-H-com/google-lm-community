"""Verify an archive file without importing database, store, API, or embedding modules."""

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from glm.archive.container import ArchiveReader, manifest
from glm.archive.settings import ArchiveSettings

_VERIFY_LOCK = threading.BoundedSemaphore(1)


def _open_reader(
    file: Any, passphrase: str | None = None, settings: ArchiveSettings | None = None
) -> ArchiveReader:
    cfg = settings or ArchiveSettings()
    return ArchiveReader(
        file,
        passphrase,
        max_record_bytes=cfg.max_record_bytes,
        max_lob_bytes=cfg.max_lob_bytes,
        max_records=cfg.max_records,
        max_inflated_bytes=cfg.max_inflated_bytes,
    )


def verify_file(
    path: Path,
    passphrase: str | None = None,
    on_bytes: Callable[[int], None] | None = None,
    *,
    settings: ArchiveSettings | None = None,
) -> dict[str, Any]:
    """Read and check an entire archive file; returns the manifest. No database needed."""
    with path.open("rb") as raw:
        return verify_stream(raw, passphrase, on_bytes, settings=settings)


def verify_stream(
    raw: BinaryIO,
    passphrase: str | None = None,
    on_bytes: Callable[[int], None] | None = None,
    *,
    settings: ArchiveSettings | None = None,
) -> dict[str, Any]:
    """Verify an open archive without changing which file is subsequently read."""
    with _VERIFY_LOCK:
        raw.seek(0)
        file = _Counting(raw, on_bytes) if on_bytes else raw
        reader = _open_reader(file, passphrase, settings)
        for _ in reader.tables():
            pass
        result = manifest(reader)
        result["file_bytes"] = raw.seek(0, 2)
        raw.seek(0)
    return result


class _Counting:
    def __init__(self, file: Any, on_bytes: Callable[[int], None]) -> None:
        self.file, self.on_bytes, self.done = file, on_bytes, 0

    def read(self, size: int) -> bytes:
        data = self.file.read(size)
        self.done += len(data)
        self.on_bytes(self.done)
        return data
