#!/usr/bin/env python3
"""Repeat the reported failures while a second full suite shares the test database.

The load suite stops between tests so all of its Oracle fixtures can be dropped.
All subprocesses are joined before this foreground command exits.
"""

import argparse
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from types import FrameType
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
TARGETS = [
    "tests/test_embed.py",
    "tests/test_evaluate.py::test_full_onnx_retrieval_matches_committed_baseline",
    "tests/test_joplin_integration.py",
    "tests/ops/test_install.py",
    "tests/ops/test_supervisor.py",
    "tests/test_answer_disconnect.py",
    "tests/test_archive_cli_api.py",
    "tests/test_archive_interrupt.py::test_consistent_snapshot_while_writing",
    "tests/test_joplin_measurements.py::test_100mb_stream_and_failed_listing",
    "tests/test_studio.py",
    "tests/test_browser_answer_contract.py",
    "tests/test_archive_takeover.py::test_live_restore_renews_lease_during_migration",
]


def main() -> int:
    def interrupted(signum: int, frame: FrameType | None) -> NoReturn:
        # The outer timeout must enter the same cleanup path as a keyboard interrupt.
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--deadline-seconds", type=int, default=7200)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    stop = args.output / f"{args.label}.stop"
    stop.unlink(missing_ok=True)
    environment = dict(os.environ)
    environment["GLM_LOAD_STOP_FILE"] = str(stop)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "dev"), environment.get("PYTHONPATH", "")]
    )
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    command = command or ["./dev/test.sh", "-v", "-s", "-m", "not live", "--durations=20", *TARGETS]
    results = []
    load_runs = []
    with (args.output / f"{args.label}-load.log").open("w") as log:

        def start_load() -> subprocess.Popen[bytes]:
            return subprocess.Popen(
                ["./dev/test.sh", "-v", "-p", "load_guard"],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=environment,
                start_new_session=True,
            )

        load = start_load()
        try:
            for attempt in range(1, args.attempts + 1):
                started = time.monotonic()
                path = args.output / f"{args.label}-{attempt}.log"
                with path.open("w") as output:
                    result = subprocess.Popen(
                        [
                            "timeout",
                            "--signal=INT",
                            "--kill-after=180",
                            str(args.deadline_seconds),
                            *command,
                        ],
                        cwd=ROOT,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    try:
                        while True:
                            try:
                                result.wait(timeout=1)
                                break
                            except subprocess.TimeoutExpired:
                                # make check includes work after pytest. Keep load present
                                # until the whole gate has finished, even if its peer ends first.
                                if load.poll() is not None:
                                    load_runs.append(load.returncode)
                                    load = start_load()
                    finally:
                        if result.poll() is None:
                            os.killpg(result.pid, signal.SIGINT)
                            result.wait(timeout=180)
                record = {
                    "attempt": attempt,
                    "exit": result.returncode,
                    "seconds": round(time.monotonic() - started, 2),
                    "load_alive": load.poll() is None,
                    "log": str(path),
                }
                results.append(record)
                print(json.dumps(record), flush=True)
        finally:
            stop.touch()
            try:
                load.wait(timeout=900)
            except subprocess.TimeoutExpired:
                os.killpg(load.pid, signal.SIGINT)
                load.wait(timeout=180)
            finally:
                stop.unlink(missing_ok=True)
                (args.output / f"{args.label}.json").write_text(
                    json.dumps(
                        {
                            "command": command,
                            "attempts": results,
                            "load_exit": load.returncode,
                            "completed_load_runs": load_runs,
                        },
                        indent=2,
                    )
                    + "\n"
                )
    return int(any(result["exit"] for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
