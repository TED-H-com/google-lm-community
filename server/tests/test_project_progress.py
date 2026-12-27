"""Offline contract for the repository's GitHub progress report."""

import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_report_tracks_stacks_and_distinguishes_draft_from_closed() -> None:
    render = runpy.run_path(str(ROOT / "dev/progress.py"))["render"]
    pull = {
        "number": 1,
        "title": "修正 | <b>\nnext",
        "isDraft": True,
        "isCrossRepository": False,
        "state": "OPEN",
        "headRefName": "first",
        "baseRefName": "main",
        "statusCheckRollup": [{"conclusion": "FAILURE"}, {"conclusion": "SUCCESS"}],
    }
    child = dict(pull, number=2, baseRefName="first", headRefName="second", state="CLOSED")
    report = render([child, pull])
    assert report == render([pull, child])
    assert "修正 &#124; &lt;b&gt; next" in report
    assert "| DRAFT | main | FAIL |" in report
    assert "| CLOSED | #1 | FAIL |" in report
    assert "| CLOSED | first |" in render([child, dict(pull, isCrossRepository=True)])


def test_report_does_not_call_missing_or_pending_checks_successful() -> None:
    checks = runpy.run_path(str(ROOT / "dev/progress.py"))["checks"]
    assert checks([]) == "—"
    assert checks([{"status": "IN_PROGRESS", "conclusion": ""}]) == "WAIT"
    assert checks([{"state": "SUCCESS"}, {"conclusion": "SUCCESS"}]) == "PASS"
    assert checks([{"conclusion": "SKIPPED"}]) == "—"
    assert checks([{"conclusion": "TIMED_OUT"}]) == "FAIL"


def test_progress_update_preserves_plan_and_rejects_broken_markers() -> None:
    module = runpy.run_path(str(ROOT / "dev/progress.py"))
    plan = (ROOT / "docs/PLAN.md").read_text()
    update = module["update"]
    changed = update(plan, "new table")
    assert changed.startswith("# ") and "flowchart" in changed
    assert "new table" in changed and changed.endswith(plan.split(module["END"])[-1])
    assert update(changed, "new table") == changed
    for invalid in ("", plan + plan, module["END"] + module["START"]):
        with pytest.raises(ValueError):
            update(invalid, "new table")
