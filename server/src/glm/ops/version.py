"""Build identity; installed wheels never depend on git being available."""

import json
import subprocess
from importlib.metadata import version
from pathlib import Path
from typing import Any

from glm.browser.settings import BrowserSettings
from glm.ops.settings import OpsSettings


def identity() -> dict[str, Any]:
    package = Path(__file__).resolve().parents[1]
    options = OpsSettings()
    info_file = options.build_info_file or (package / "build-info.json")
    result: dict[str, Any] = {
        "version": version("google-lm"),
        "commit": "unknown",
        "built_at": None,
        "web_built_at": None,
        "web_commit": None,
    }
    try:
        result.update(json.loads(info_file.expanduser().read_text()))
    except (OSError, ValueError):
        root = package.parents[2]
        if (root / ".git").exists():
            try:
                result["commit"] = subprocess.check_output(
                    ["git", "-C", str(root), "rev-parse", "HEAD"],
                    timeout=1,
                    stderr=subprocess.DEVNULL,
                    text=True,
                ).strip()
            except (OSError, subprocess.SubprocessError):
                pass
    web_info = options.build_info_file or (
        BrowserSettings().web_dist.expanduser().resolve().parent / "build-info.json"
    )
    try:
        web = json.loads(web_info.expanduser().read_text())
        result["web_built_at"] = web.get("web_built_at") or web.get("built_at")
        result["web_commit"] = web.get("web_commit") or web.get("commit")
    except (OSError, ValueError):
        pass
    return result
