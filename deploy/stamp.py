"""Copy production assets and stamp the Python package and web build outside web_dist."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

root = Path(__file__).resolve().parents[1]
if len(sys.argv) > 1:
    package = Path(sys.argv[1]).resolve()
else:
    package = root / "server/src/glm"
target = package / "web_dist"
source = Path(os.environ.get("GLM_WEB_DIST_SOURCE") or (root / "web/dist"))
if target.is_dir():
    shutil.rmtree(target)
if source.is_dir():
    shutil.copytree(source, target)
    (target / "build-info.json").unlink(missing_ok=True)
version = tomllib.loads((root / "server/pyproject.toml").read_text())["project"]["version"]
if (root / "REVISION").exists():
    commit = (root / "REVISION").read_text().strip()
else:
    commit = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True, timeout=2
    ).strip()
built_at = datetime.now(UTC).isoformat()
data = {
    "version": version,
    "commit": commit,
    "built_at": built_at,
    "web_built_at": built_at if (target / "index.html").is_file() else None,
    "web_commit": commit if (target / "index.html").is_file() else None,
}
(package / "build-info.json").write_text(json.dumps(data, indent=2) + "\n")
