#!/usr/bin/env bash
# Build a disposable evaluation notebook, run retrieval evaluation, compare against
# the committed baseline and thresholds, and drop the disposable schema on exit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UV=(uv --directory "$ROOT/server" run)
BASELINE="${GLM_EVAL_BASELINE:-$ROOT/eval/baselines/retrieval.json}"
THRESHOLDS="${GLM_EVAL_THRESHOLDS:-$ROOT/eval/baselines/thresholds.json}"
EMBEDDING="${GLM_EVAL_EMBEDDING:-oracle_onnx}"

# A new schema must never inherit results from a previous run.
if [[ -n "${GLM_EVAL_OUTPUT:-}" ]]; then
  for path in "$GLM_EVAL_OUTPUT" "$GLM_EVAL_OUTPUT.jsonl"; do
    if [[ -e "$path" || -L "$path" ]]; then
      echo "Error: evaluation output already exists: $path; choose a new GLM_EVAL_OUTPUT" >&2
      exit 1
    fi
  done
fi

for var in GLM_TEST_ADMIN_DSN GLM_TEST_ADMIN_USER GLM_TEST_ADMIN_PASSWORD; do
  if [[ -z "${!var:-}" ]]; then
    echo "Error: $var must be set in the environment" >&2
    exit 1
  fi
done

STARTED="$(date +%s)"
TMP_DIR="$(mktemp -d)"
SCHEMA_NAME="GLMT_$(python3 -c 'import secrets; print(secrets.token_hex(12).upper())')"
export GLM_EVAL_SCHEMA_PASSWORD
GLM_EVAL_SCHEMA_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export GLM_DATABASES_FILE="$TMP_DIR/databases.toml"
export GLM_SPOOL_DIR="$TMP_DIR/spool"
RESULT_PATH="${GLM_EVAL_OUTPUT:-$TMP_DIR/retrieval-new.json}"

cat >"$GLM_DATABASES_FILE" <<EOF
[databases.eval]
dsn = "$GLM_TEST_ADMIN_DSN"
user = "$SCHEMA_NAME"
password_env = "GLM_EVAL_SCHEMA_PASSWORD"
quota_gb = 20
EOF

cleanup() {
  local status=$?
  "${UV[@]}" python - "$SCHEMA_NAME" <<'PY' || true
import asyncio, os, sys
import oracledb
from glm.db.sql import error_code
from glm.store.evaluate import drop_owned_schema, schema_exists

async def drop(name: str) -> None:
    async with oracledb.connect_async(
        dsn=os.environ["GLM_TEST_ADMIN_DSN"],
        user=os.environ["GLM_TEST_ADMIN_USER"],
        password=os.environ["GLM_TEST_ADMIN_PASSWORD"],
    ) as conn:
        if not await schema_exists(conn, name):
            return
        for attempt in range(100):
            try:
                await drop_owned_schema(conn, name)
                return
            except Exception as exc:
                if error_code(exc) != 1940 or attempt == 99:
                    raise
                await asyncio.sleep(0.1)

asyncio.run(drop(sys.argv[1]))
PY
  rm -rf "$TMP_DIR"
  exit "$status"
}
trap cleanup EXIT

echo "==> Checking evaluation corpus and questions..."
"${UV[@]}" glm eval check >/dev/null

echo "==> Bootstrapping and initializing disposable schema $SCHEMA_NAME ($EMBEDDING)..."
"${UV[@]}" glm db bootstrap eval \
  --admin-user "$GLM_TEST_ADMIN_USER" \
  --admin-password-env GLM_TEST_ADMIN_PASSWORD >/dev/null
"${UV[@]}" glm db init eval \
  --title "Disposable evaluation" \
  --embedding "$EMBEDDING" >/dev/null

echo "==> Ingesting evaluation corpus via job queue and worker..."
"${UV[@]}" glm eval build eval >/dev/null

echo "==> Running retrieval evaluation..."
"${UV[@]}" glm eval retrieval eval --output "$RESULT_PATH" --fresh-output >/dev/null

echo "==> Comparing against committed baseline..."
"${UV[@]}" glm eval compare "$BASELINE" "$RESULT_PATH" --thresholds "$THRESHOLDS"

ENDED="$(date +%s)"
echo "==> Evaluation gate passed in $((ENDED - STARTED))s."
