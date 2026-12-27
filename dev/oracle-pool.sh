#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  up|rm) ;;
  *) echo 'usage: oracle-pool.sh up N (1..10) | rm [--yes]' >&2; exit 2 ;;
esac
source ./dev/oracle-env.sh
exec python3 ./dev/oracle-local.py "$@"
