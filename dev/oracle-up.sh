#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source ./dev/oracle-env.sh
exec python3 ./dev/oracle-local.py single "$@"
