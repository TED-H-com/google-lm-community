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
# Require exported test credentials; never read the operator's private dev.env.
export GLM_TEST_ADMIN_DSN="${GLM_TEST_ADMIN_DSN:-127.0.0.1:${GLM_ORACLE_PORT:-15210}/FREEPDB1}"
export GLM_TEST_ADMIN_USER="${GLM_TEST_ADMIN_USER:-SYSTEM}"
export GLM_TEST_ADMIN_PASSWORD="${GLM_TEST_ADMIN_PASSWORD:-${GLM_ORACLE_PASSWORD:-${ORACLE_PWD:-}}}"
# A clean checkout can reuse installed package caches without network access.
if [[ ! -d web/node_modules ]]; then
  pnpm --dir web install --frozen-lockfile --offline
fi
export UV_OFFLINE=1
# Own the harness directly so the launcher's wait covers its entire cleanup.
python=$(uv --directory server run python -c 'import sys; print(sys.executable)')
cd server
exec python3 tests/isolation_support.py "$python" ../web/scripts/e2e-live.py
