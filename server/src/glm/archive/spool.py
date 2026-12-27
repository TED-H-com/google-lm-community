"""Atomic disk accounting for temporary archives, shared by uploads and copies.

The lock is on the directory descriptor, not a persistent state file. It is released
by the kernel even on SIGKILL. Every cooperating writer measures and writes while
holding it; completed spool files count until the owning restore removes them.
"""

import fcntl
import os
from pathlib import Path
from typing import BinaryIO

from glm.archive.errors import ArchiveTooLarge


def usage(directory: Path) -> int:
    total = 0
    for path in directory.iterdir():
        try:
            if path.is_file():
                total += path.stat().st_size
        except FileNotFoundError:
            pass  # Another completed restore removed its own file.
    return total


def write(directory: Path, file: BinaryIO, data: bytes, limit: int) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if usage(directory) + len(data) > limit:
            raise ArchiveTooLarge(
                f"Archive temporary files would exceed the {limit} byte spool limit. "
                "Wait for other restores to finish or increase GLM_ARCHIVE_MAX_SPOOL_BYTES."
            )
        file.write(data)
        file.flush()  # The next writer's stat must see these bytes.
    finally:
        os.close(descriptor)


def reserve(directory: Path, file: BinaryIO, size: int, limit: int) -> None:
    """Count space for an anonymous snapshot using a sparse, temporary reservation."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if usage(directory) + size > limit:
            raise ArchiveTooLarge(
                f"Archive temporary files would exceed the {limit} byte spool limit. "
                "Wait for other restores to finish or increase GLM_ARCHIVE_MAX_SPOOL_BYTES."
            )
        current = file.seek(0, os.SEEK_END)
        file.truncate(current + size)
    finally:
        os.close(descriptor)
