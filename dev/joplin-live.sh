#!/usr/bin/env bash
# Installs only the released npm test client; never runs the reference clone.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -z "${GLM_JOPLIN_BINARY:-}" ]]; then
  mkdir -p "$HOME/agent-work/tmp/joplin"
  client_dir=$(mktemp -d "$HOME/agent-work/tmp/joplin/w1-client-XXXXXXXX")
  trap 'rm -rf -- "$client_dir"' EXIT
  timeout 600 npm install --prefix "$client_dir" joplin --no-audit --no-fund
  export GLM_JOPLIN_BINARY="$client_dir/node_modules/.bin/joplin"
fi
timeout 600 ./dev/test.sh -o addopts='' -m live tests/test_joplin_live.py -v -s "$@"
