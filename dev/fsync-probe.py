#!/usr/bin/env python3
"""Measure synchronous 4 KiB write latency on a disk-backed directory."""

import argparse
import os
import statistics
import tempfile
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    samples = []
    block = os.urandom(4096)
    with tempfile.TemporaryFile(dir=args.directory, prefix="glm-fsync-") as file:
        for _ in range(300):
            os.lseek(file.fileno(), 0, os.SEEK_SET)
            started = time.perf_counter_ns()
            os.write(file.fileno(), block)
            os.fdatasync(file.fileno())
            samples.append((time.perf_counter_ns() - started) / 1_000_000)
    samples.sort()
    print(
        f"{args.directory}: 300 x 4 KiB write + fdatasync: "
        f"median {statistics.median(samples):.3f} ms, "
        f"p90 {samples[269]:.3f} ms, max {max(samples):.3f} ms"
    )


if __name__ == "__main__":
    main()
