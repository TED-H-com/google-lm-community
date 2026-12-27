#!/usr/bin/env bash
# Run from a clone. No sudo, system packages, database provisioning or cloud calls.
set -euo pipefail
usage() {
  printf '%s\n' \
    'Usage: deploy/install.sh [--check] [--local-db]' \
    '  --check     Check requirements and exit without installing. / 只檢查需求，不執行安裝。' \
    '  --local-db  Also check for Docker; does not start Oracle. / 同時檢查 Docker，不啟動 Oracle。' \
    '  -h, --help  Show this help and exit. / 顯示說明後結束。'
}
check=0
local_db=0
while (($#)); do
  case "$1" in
    --check) check=1 ;;
    --local-db) local_db=1 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option / 不明選項: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
root=$(cd "$(dirname "$0")/.." && pwd)
missing=0
for tool in uv node pnpm git; do
  if ! command -v "$tool" >/dev/null; then
    echo "Missing $tool; install it before continuing. / 缺少 $tool，請先安裝後再繼續。"
    missing=1
  fi
done
if ((local_db)) && ! command -v docker >/dev/null; then
  echo "Missing Docker for the requested local database. / 缺少本機資料庫所需的 Docker，請先安裝 Docker。"
  missing=1
fi
if ! command -v node >/dev/null || ! node -e 'if(Number(process.versions.node.split(".")[0])<24)process.exit(1)' 2>/dev/null; then
  echo "Node 24 or newer is required for page rendering. Install Node 24 LTS and put its bin directory on PATH. / 頁面轉譯需要 Node 24 以上版本。請安裝 Node 24 LTS 並將其 bin 目錄加入 PATH。"
  missing=1
fi
python_runtime=""
if command -v uv >/dev/null; then
  python_runtime=$(uv python find --no-python-downloads 3.12 2>/dev/null || true)
fi
if [[ -z "$python_runtime" ]]; then
  echo "Python 3.12 is required; run uv python install 3.12. / 需要 Python 3.12；請執行 uv python install 3.12。"
  missing=1
fi
seccomp_python=${python_runtime:-$(command -v python3 2>/dev/null || true)}
if [[ -z "$seccomp_python" ]] || ! "$seccomp_python" -c 'import ctypes, sys; assert sys.platform == "linux"; lib = ctypes.CDLL("libseccomp.so.2"); assert all(hasattr(lib, fn) for fn in ("seccomp_init", "seccomp_rule_add", "seccomp_load", "seccomp_release"))' 2>/dev/null; then
  echo "libseccomp is required for page rendering. Install libseccomp2 (Debian/Ubuntu: sudo apt install libseccomp2) or libseccomp (Fedora: sudo dnf install libseccomp). / 隔離的頁面轉譯器需要 Linux libseccomp（libseccomp.so.2）。請安裝 libseccomp2（Debian/Ubuntu：sudo apt install libseccomp2）或 libseccomp（Fedora：sudo dnf install libseccomp）。"
  missing=1
fi
if [[ ! -f "$root/server/src/glm/pages/renderer.mjs" || ! -f "$root/server/src/glm/pages/sandbox.py" ]]; then
  echo "The page renderer is not built; run make web. / 頁面轉譯器尚未建置；請執行 make web。"
  missing=1
fi
if ((missing == 0)); then
  node_bin=$(command -v node)
  bundle_path=$(cd "$(dirname "$root/server/src/glm/pages/renderer.mjs")" && pwd)/renderer.mjs
  if ! "$python_runtime" -I "$root/server/src/glm/pages/sandbox.py" "$node_bin" --permission --allow-fs-read="$bundle_path" --jitless --disallow-code-generation-from-strings --max-old-space-size=96 "$bundle_path" <<<'{"draft":"## Check\nOk.","citations":{},"options":{"lang":"en"}}' >/dev/null 2>&1; then
    echo "Isolated page renderer failed to start. Install Node 24 LTS and libseccomp2 (Debian/Ubuntu: sudo apt install libseccomp2) or libseccomp (Fedora: sudo dnf install libseccomp); run make web. / 隔離的頁面轉譯器無法啟動。請安裝 Node 24 LTS 與 libseccomp2（Debian/Ubuntu：sudo apt install libseccomp2）或 libseccomp（Fedora：sudo dnf install libseccomp），再執行 make web。"
    missing=1
  fi
fi
((missing == 0)) || exit 1
echo "Requirements present. System packages, Docker and systemd are managed separately."
((check == 0)) || exit 0
umask 077
install_root=${GLM_INSTALL_ROOT:-"$HOME/.local/share/google-lm"}
config=${GLM_CONFIG_DIR:-"$HOME/.config/google-lm"}
mkdir -p "$install_root/releases" "$config" "$HOME/.local/bin"
chmod 700 "$config"
if [[ "${GLM_SKIP_WEB_BUILD:-0}" != 1 ]]; then
  pnpm --dir "$root/web" install --frozen-lockfile --prefer-offline
  VITE_MOCK_API=off pnpm --dir "$root/web" build
fi
if [[ "${GLM_INSTALL_STAGE:-0}" == 1 && -d "$root/web/node_modules" ]]; then
  python3 - "$root/web/node_modules" "$root/FREED_BYTES" <<'PY'
import os, sys
from pathlib import Path
total = 0
for dirpath, _, filenames in os.walk(sys.argv[1], followlinks=False):
    for f in filenames:
        try:
            total += os.lstat(os.path.join(dirpath, f)).st_size
        except OSError:
            pass
Path(sys.argv[2]).write_text(str(total) + "\n")
PY
  rm -rf "$root/web/node_modules"
fi
# A staged upgrade may come from an older installer with no feature manifest.
# Preserve known optional distributions from the selected release, not arbitrary
# environment values. An explicit GLM_UV_SYNC_ARGS (even empty) is an override.
installed_extras() {
  "$1" -I - <<'PY'
from importlib.metadata import PackageNotFoundError, distribution

features = {"cloud": "oci", "discord": "discord.py", "speech-edge": "edge-tts"}
found = []
for feature, package in features.items():
    try:
        distribution(package)
    except PackageNotFoundError:
        continue
    found.append(feature)
print(" ".join(found))
PY
}

carry_extras=0
inherited=()
if [[ "${GLM_INSTALL_STAGE:-0}" == 1 && ! -v GLM_UV_SYNC_ARGS ]]; then
  previous="$install_root/current/bin/python"
  if [[ ! -x "$previous" ]]; then
    echo "Cannot check optional features of the selected release." >&2
    exit 1
  fi
  wanted=$(installed_extras "$previous")
  read -r -a features <<< "$wanted"
  for feature in "${features[@]}"; do
    case "$feature" in
      cloud|discord|speech-edge) inherited+=(--extra "$feature") ;;
      *) echo "Unexpected installed feature: $feature" >&2; exit 1 ;;
    esac
  done
  carry_extras=1
fi
release=$(mktemp -d "$install_root/releases/release-XXXXXXXX")
trap 'rm -rf "$release"; echo "Install failed; the previous current release was retained. Inspect the output above." >&2' ERR
# shellcheck disable=SC2086
UV_PROJECT_ENVIRONMENT="$release" uv sync --project "$root/server" --locked --no-dev --no-editable --reinstall-package google-lm --python 3.12 ${GLM_UV_SYNC_ARGS:-} "${inherited[@]}"
if ((carry_extras)); then
  actual=$(installed_extras "$release/bin/python")
  if [[ "$actual" != "$wanted" ]]; then
    echo "Staged release did not preserve optional features; the selected release was not changed." >&2
    rm -rf -- "$release"
    exit 1
  fi
fi
glm_pkg=$("$release/bin/python" -c 'import glm; from pathlib import Path; print(Path(glm.__file__).resolve().parent)')
"$release/bin/python" "$root/deploy/stamp.py" "$glm_pkg"
if [[ "${GLM_INSTALL_STAGE:-0}" == 1 && -n "${GLM_STAGE_OUT:-}" ]]; then
  printf '%s\n' "$release" > "$GLM_STAGE_OUT"
  exit 0
fi
if [[ ! -e "$config/databases.toml" ]]; then
  { echo '# Add one [databases.SLUG] entry per notebook. See docs/INSTALL.md.'; sed 's/^/# /' "$root/databases.example.toml"; } > "$config/databases.toml"
  chmod 600 "$config/databases.toml"
fi
if [[ ! -e "$config/models.toml.example" ]]; then
  { echo '# Copy to models.toml to pin profiles; leave models.toml absent for CLI runner discovery.'; cat "$root/models.example.toml"; } > "$config/models.toml.example"
  chmod 600 "$config/models.toml.example"
fi
if [[ ! -e "$config/service.env" ]]; then
  GLM_INSTALL_ROOT="$install_root" GLM_CONFIG_DIR="$config" "$release/bin/python" - <<'PY'
import os
import secrets
from pathlib import Path
from glm.ops.environment import quote
config = Path(os.environ["GLM_CONFIG_DIR"])
values = {
    "GLM_SERVICE_EXECUTABLE": str(Path(os.environ["GLM_INSTALL_ROOT"]) / "current/bin/glm"),
    "GLM_DATABASES_FILE": str(config / "databases.toml"),
    "GLM_MODELS_FILE": str(config / "models.toml"),
    "GLM_OWNER_TOKEN": secrets.token_urlsafe(48),
    "GLM_SESSION_SECRET": secrets.token_urlsafe(48),
    "GLM_HOST": "127.0.0.1",
    "GLM_PORT": os.environ.get("GLM_PORT", "8000"),
    "GLM_AUTH_DISABLED": "false",
}
env_path = config / "service.env"
with env_path.open("x") as f:
    f.write("# Literal KEY=\"value\" assignments; never source this file as a shell script.\n")
    for key, value in values.items():
        f.write(f"{key}={quote(value)}\n")
env_path.chmod(0o600)
PY
fi
# The release is complete; later activation errors must not delete a selected release.
trap - ERR
GLM_INSTALL_ROOT="$install_root" GLM_RELEASE="$release" "$release/bin/python" - <<'PY'
import os
from pathlib import Path
root = Path(os.environ["GLM_INSTALL_ROOT"])
for link_name in ("current", "venv"):
    pending = root / f"{link_name}.new"
    pending.unlink(missing_ok=True)
    pending.symlink_to(os.environ["GLM_RELEASE"])
    pending.replace(root / link_name)
PY
if [[ "${GLM_INSTALL_STAGE:-0}" != 1 ]]; then
  ln -sfn "$root" "$install_root/source"
  ln -sfn "$install_root/current/bin/glm" "$HOME/.local/bin/glm"
fi
echo "Installed. Add $HOME/.local/bin to PATH."
echo "Owner token is in the private $config/service.env; it was not printed."
if GLM_CONFIG_DIR="$config" "$install_root/current/bin/glm" doctor; then
  echo "Ready. Run 'glm service install' (systemd) or 'glm up' (foreground)."
else
  echo "Next steps:"
  echo "  1. Database: run 'glm cloud create <slug> --profile <oci-profile> --title \"<title>\"' (Autonomous AI Database) or 'make dev-db', 'glm db bootstrap <slug> ...', and 'glm db init <slug> --title \"<title>\"' (local Oracle Free)."
  echo "  2. Models:   sign in to a CLI runner (claude, codex, agy, grok) or copy $config/models.toml.example to $config/models.toml."
  echo "  3. Start:    run 'glm service install' or 'glm up', then re-run 'glm doctor'."
  echo "See docs/INSTALL.md or docs/INSTALL.zh-TW.md."
fi
