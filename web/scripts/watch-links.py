"""Run a browser suite while recording host link notifications, without changing interfaces."""

import argparse
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("a foreground command is required")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w") as links:
        links.write(json.dumps({"started": datetime.now(UTC).isoformat()}) + "\n")
        links.flush()
        monitor = subprocess.Popen(
            ["ip", "-ts", "monitor", "link"],
            stdin=subprocess.DEVNULL,
            stdout=links,
            stderr=subprocess.STDOUT,
        )
        try:
            return subprocess.run(args.command, stdin=subprocess.DEVNULL, check=False).returncode
        finally:
            monitor.terminate()
            monitor.wait(timeout=5)
            links.write(json.dumps({"finished": datetime.now(UTC).isoformat()}) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
