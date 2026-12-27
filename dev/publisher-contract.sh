#!/usr/bin/env bash
# Real publisher/client contract with a disposable local Oracle notebook.
set -euo pipefail
exec </dev/null
if [[ $# != 1 || ! -f "$1/Makefile" ]]; then
  echo 'Usage: dev/publisher-contract.sh /path/to/curator-checkout' >&2
  exit 2
fi
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TB=$(cd "$1" && pwd)
go_cmd=$(command -v go || true)
if [[ -z "$go_cmd" && -x "$HOME/.local/go/bin/go" ]]; then go_cmd=$HOME/.local/go/bin/go; fi
[[ -n "$go_cmd" ]] || { echo 'Go is required on PATH (or at ~/.local/go/bin/go)' >&2; exit 2; }
: "${GLM_TEST_ADMIN_DSN:?Export the lane dev Oracle DSN}"
: "${GLM_TEST_ADMIN_USER:?Export the dev Oracle admin user}"
: "${GLM_TEST_ADMIN_PASSWORD:?Export the dev Oracle admin password}"
umask 077
# Disk-backed scratch, independent of TMPDIR (which may point at tmpfs).
scratch=$(mktemp -d /var/tmp/glm-publisher-contract.XXXXXXXX)
chmod 0700 "$scratch"
runner=
isolated=(env
  "HOME=$scratch/home"
  "GLM_CONFIG_DIR=$scratch/config"
  "GLM_DATABASES_FILE=$scratch/config/databases.toml"
  "GLM_MODELS_FILE=$scratch/config/models.toml"
  "GLM_CHANNELS_FILE=$scratch/config/channels.toml"
  "GLM_CLOUD_CONFIG_DIR=$scratch/config/cloud"
  "GLM_OCI_CONFIG_FILE=$scratch/config/oci.config"
  "GLM_SPOOL_DIR=$scratch/spool"
  "GLM_CLI_TEMP_DIR=$scratch/cli-tmp"
  "GLM_MODEL_CACHE=$scratch/model-cache"
  "TMPDIR=$scratch/tmp"
  "UV_OFFLINE=1"
  "GLM_CONTRACT_GO_DIR=$(dirname "$go_cmd")"
  "UV_CACHE_DIR=${UV_CACHE_DIR:-$HOME/.cache/uv}"
  "GOMODCACHE=${GOMODCACHE:-${GOPATH:-$HOME/go}/pkg/mod}"
)
cleanup() {
  status=$?
  trap - EXIT INT TERM
  if [[ -n "$runner" ]]; then
    kill -TERM "$runner" 2>/dev/null || true
    wait "$runner" 2>/dev/null || true
  fi
  if ! "${isolated[@]}" timeout 90 uv --directory "$ROOT/server" run python \
    "$ROOT/dev/publisher_contract.py" cleanup "$scratch"; then
    echo 'Publisher contract cleanup failed; inspect the disposable schema reported above.' >&2
    [[ $status != 0 ]] || status=1
  fi
  rm -rf -- "$scratch"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -p "$scratch/home" "$scratch/config" "$scratch/tmp"
"${isolated[@]}" timeout --signal=TERM --kill-after=45 900 \
  uv --directory "$ROOT/server" run python "$ROOT/dev/publisher_contract.py" run "$scratch" "$TB" &
runner=$!
set +e
wait "$runner"
status=$?
set -e
runner=
exit "$status"
