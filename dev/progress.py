"""Refresh the PR table in docs/PLAN.md using the authenticated GitHub CLI."""

import argparse
import html
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

PLAN = Path(__file__).resolve().parents[1] / "docs/PLAN.md"
REPO = "TED-H-com/google-lm-community"
START = "<!-- pull-requests:start -->"
END = "<!-- pull-requests:end -->"


def checks(runs: list[dict[str, Any]]) -> str:
    states = {run.get("conclusion") or run.get("state") for run in runs}
    if states & {
        "FAILURE",
        "ERROR",
        "TIMED_OUT",
        "CANCELLED",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
        "STALE",
    }:
        return "FAIL"
    if states - {"SUCCESS", "SKIPPED", "NEUTRAL"}:
        return "WAIT"
    return "PASS" if "SUCCESS" in states else "—"


def cell(value: str) -> str:
    text = html.escape(" ".join(value.split()))
    return re.sub(r"[|\\`*_\[\]~!@]", lambda m: f"&#{ord(m[0])};", text)


def render(pulls: list[dict[str, Any]]) -> str:
    heads = {
        p["headRefName"]: p["number"]
        for p in pulls
        if p["state"] == "OPEN" and not p["isCrossRepository"]
    }
    totals: Counter[str] = Counter()
    lines = ["| PR | 狀態 State | 基底 Base | CI | 工作 Work |", "|---|---|---|---|---|"]
    for p in sorted(pulls, key=lambda p: p["number"]):
        state = "DRAFT" if p["state"] == "OPEN" and p["isDraft"] else p["state"]
        totals[state] += 1
        base = p["baseRefName"]
        parent = f"#{heads[base]}" if base in heads else cell(base)
        number = p["number"]
        link = f"[#{number}](https://github.com/{REPO}/pull/{number})"
        ci = checks(p["statusCheckRollup"])
        lines.append(f"| {link} | {state} | {parent} | {ci} | {cell(p['title'])} |")
    summary = " · ".join(f"{k} {totals[k]}" for k in ("MERGED", "OPEN", "DRAFT", "CLOSED"))
    return summary + "\n\n" + "\n".join(lines)


def update(plan: str, report: str) -> str:
    if plan.count(START) != 1 or plan.count(END) != 1 or plan.index(START) > plan.index(END):
        raise ValueError("Invalid PR table markers / PR 表格標記有誤")
    return plan.split(START)[0] + START + "\n\n" + report + "\n\n" + END + plan.split(END)[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Compare with GitHub / 比對 GitHub")
    mode.add_argument("--write", action="store_true", help="Update the table / 更新表格")
    args = parser.parse_args()
    fields = (
        "number,title,state,isDraft,isCrossRepository,headRefName,baseRefName,statusCheckRollup"
    )
    try:
        raw = subprocess.check_output(
            ["gh", "pr", "list", "-R", REPO, "--state", "all", "--limit", "1000", "--json", fields],
            timeout=60,
        )
        pulls = json.loads(raw)
        if len(pulls) >= 1000:
            raise ValueError("Possibly truncated PR list / PR 清單可能不完整")
        report = render(pulls)
        if not (args.check or args.write):
            print(report)
            return 0
        plan = PLAN.read_text(encoding="utf-8")
        result = update(plan, report)
        if result != plan:
            if args.check:
                print("Progress changed / 進度有變動，請執行 python3 dev/progress.py --write")
                return 1
            PLAN.write_text(result, encoding="utf-8")
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Cannot refresh / 無法更新 — {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
