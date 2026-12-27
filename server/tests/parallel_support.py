"""Coordinate tests whose latency assertions need the other Oracle test workers idle."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def oracle_test_lock(directory: Path, *, exclusive: bool) -> Iterator[None]:
    import fcntl

    # The instances share host storage. All local workers share this run's disk
    # basetemp; no application state or lock survives the test run.
    with (directory / "oracle-timing.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
