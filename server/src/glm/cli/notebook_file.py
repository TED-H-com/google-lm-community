"""Exclusive owner-only files for notebook content written by a command."""

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

OVERWRITE_HELP = "Replace an existing destination file. 覆寫既有目的地檔案。"


@contextmanager
def open_notebook_file(path: Path, *, overwrite: bool = False) -> Iterator[BinaryIO]:
    """Create ``path`` with mode 0600.

    Without ``overwrite`` the name is taken exclusively and an existing file is left
    untouched. With ``overwrite`` the bytes land in a 0600 temporary file in the same
    directory and replace the destination with ``os.replace``.
    """
    if overwrite:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.partial")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as file:
                yield file
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as file:
            yield file
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def write_notebook_file(path: Path, data: bytes | str, *, overwrite: bool = False) -> None:
    payload = data.encode("utf-8") if isinstance(data, str) else data
    with open_notebook_file(path, overwrite=overwrite) as file:
        file.write(payload)
