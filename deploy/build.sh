#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
pnpm --dir web install --frozen-lockfile
VITE_MOCK_API=off pnpm --dir web build
uv run --no-project --python 3.12 deploy/stamp.py
