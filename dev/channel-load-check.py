"""Repeat the two ingress regressions alongside a full real-Oracle pytest run.

Run from the repository root: python3 dev/channel-load-check.py REPORT_DIRECTORY LABEL.
Both children are joined; pytest-disktmp is supplied by dev/test.sh.
"""

import concurrent.futures
import pathlib
import subprocess
import sys
import time

directory = pathlib.Path(sys.argv[1])
label = sys.argv[2]
tests = [
    "tests/test_channels.py::test_pair_question_capture_notify",
    "tests/test_channels.py::test_two_accounts_notebooks_and_unreachable_database",
]


def run(name: str, arguments: list[str]) -> int:
    started = time.monotonic()
    with (directory / f"load-{label}-{name}.log").open("w") as output:
        result = subprocess.run(
            ["timeout", "6500", "./dev/test.sh", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            check=False,
        )
    print(f"{name}: exit={result.returncode}, elapsed={time.monotonic() - started:.2f}s", flush=True)
    return result.returncode


with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    full = pool.submit(run, "full", [])
    codes = [run(f"attempt-{attempt}", tests) for attempt in range(1, 4)]
    codes.append(full.result())
sys.exit(bool(any(codes)))
