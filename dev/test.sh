#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# A test run needs no input. Taking it from the terminal lets a run that is not the terminal's
# foreground job be stopped for ever (some `timeout` implementations start it that way, and
# Python's line editor then touches the terminal settings). GLM_TEST_STDIN=1 keeps the terminal,
# for a debugger.
if [[ -z "${GLM_TEST_STDIN:-}" ]]; then
  exec </dev/null
fi
# Test credentials must be explicitly exported. Never source the operator's
# private configuration (including dev.env) as a test-run side effect.
export GLM_TEST_ADMIN_DSN="${GLM_TEST_ADMIN_DSN:-127.0.0.1:${GLM_ORACLE_PORT:-15210}/FREEPDB1}"
export GLM_TEST_ADMIN_USER="${GLM_TEST_ADMIN_USER:-SYSTEM}"
export GLM_TEST_ADMIN_PASSWORD="${GLM_TEST_ADMIN_PASSWORD:-${GLM_ORACLE_PASSWORD:-${ORACLE_PWD:-}}}"
parallel=()
IFS=',' read -r -a test_dsns <<< "${GLM_TEST_ADMIN_DSNS:-}"
if (( ${#test_dsns[@]} > 1 )); then
  # Fast-storage full-suite runs were clean at one worker per instance, not two.
  # Do not size Oracle workers from the host CPU count; see dev/README.md.
  # Caller options follow these defaults, so focused experiments can override -n/--dist.
  parallel=(-n "${#test_dsns[@]}" --dist=load --max-worker-restart=0)
fi
if command -v pytest-disktmp >/dev/null; then
  exec python3 server/tests/isolation_support.py pytest-disktmp uv --directory server run pytest -q "${parallel[@]}" "$@"
fi
# Portable disk-backed fallback for fresh clones without the host wrapper.
base=$(mktemp -d "$HOME/agent-work/tmp/pytest/glm-XXXXXXXX" 2>/dev/null) || {
  mkdir -p "$HOME/agent-work/tmp/pytest"
  base=$(mktemp -d "$HOME/agent-work/tmp/pytest/glm-XXXXXXXX")
}
trap 'rm -rf -- "$base"' EXIT
python3 server/tests/isolation_support.py uv --directory server run pytest -q --basetemp "$base" "${parallel[@]}" "$@"
