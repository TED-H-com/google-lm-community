# Shared local development defaults. Explicit caller values take precedence.
if [[ -f "$HOME/.config/google-lm/dev.env" ]]; then
  preset="$(export -p | grep -E '^declare -x (GLM_|ORACLE_PWD)' || true)"
  set -a
  source "$HOME/.config/google-lm/dev.env"
  set +a
  eval "$preset"
  unset preset
fi
export ORACLE_PWD="${GLM_ORACLE_PASSWORD:-${ORACLE_PWD:-${GLM_TEST_ADMIN_PASSWORD:-}}}"
