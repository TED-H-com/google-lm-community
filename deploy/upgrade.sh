#!/usr/bin/env bash
# Stage a release before downtime; retain the previous venv and additive schema.
set -Eeuo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
usage() {
  echo "Usage: deploy/upgrade.sh [--name NAME] [--system] [--no-fetch] [REF]" >&2
}
ref=""
ref_set=0
name=${GLM_SERVICE_NAME:-google-lm}
system_flag=()
no_fetch=0
while (($#)); do
  case "$1" in
    --name)
      if (($# < 2)) || [[ "$2" == -* ]]; then usage; exit 2; fi
      name="$2"
      shift 2
      ;;
    --system)
      system_flag=(--system)
      shift
      ;;
    --no-fetch)
      no_fetch=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      usage
      exit 2
      ;;
    *)
      if ((ref_set)); then
        usage
        exit 2
      fi
      ref="$1"
      ref_set=1
      shift
      ;;
  esac
done
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { usage; exit 2; }

if [[ ${GLM_UPGRADE_HEALTH_SECONDS-90} =~ ^0*([1-9][0-9]{0,2})$ ]] && ((BASH_REMATCH[1] <= 900)); then
  health_seconds=${BASH_REMATCH[1]}
else
  echo "GLM_UPGRADE_HEALTH_SECONDS must be a whole number from 1 to 900." >&2
  exit 2
fi

user_home="$HOME"
user_command=()
if ((${#system_flag[@]})) && [[ -n "${SUDO_USER:-}" ]]; then
  user_home=$(python3 -c 'import os, pwd; print(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir)')
  export HOME="$user_home"
  user_command=(runuser -u "$SUDO_USER" --)
fi
install_root=${GLM_INSTALL_ROOT:-"$user_home/.local/share/google-lm"}
config=${GLM_CONFIG_DIR:-"$user_home/.config/google-lm"}

# Lock the installation directory itself: no stale lockfile or ownership split
# between user and system upgrades. Keep it through recovery and pruning.
[[ -d "$install_root" ]] || { echo "Run deploy/install.sh first." >&2; exit 1; }
command -v flock >/dev/null || { echo "Upgrade requires flock (util-linux)." >&2; exit 1; }
if ! exec {upgrade_lock}<"$install_root"; then
  echo "Cannot open the installation directory for upgrade locking." >&2
  exit 1
fi
if flock -n -E 75 "$upgrade_lock"; then
  :
else
  lock_status=$?
  if ((lock_status == 75)); then
    echo "An upgrade is already running for this installation. Retry after it finishes." >&2
  else
    echo "Cannot lock the installation for upgrade." >&2
  fi
  exit "$lock_status"
fi

# Close the lock descriptor for the whole command group. Bash keeps its saved
# copy close-on-exec until the group ends, so even a daemonized helper cannot
# keep the lock alive. The same shell still handles signals and recovery.
{
old=$(readlink -f "$install_root/current" 2>/dev/null || true)
old_venv=$(readlink -f "$install_root/venv" 2>/dev/null || true)
[[ -n "$old" && -x "$old/bin/glm" ]] || { echo "Run deploy/install.sh first." >&2; exit 1; }
[[ -z "$(git -C "$root" status --porcelain)" ]] || {
  echo "Commit or stash checkout changes before upgrading." >&2
  exit 1
}

if ((!no_fetch)) && git -C "$root" remote get-url origin >/dev/null 2>&1; then
  git -C "$root" fetch --tags origin
fi
if ((!ref_set)); then
  if ((!no_fetch)) && git -C "$root" rev-parse --verify "origin/main^{commit}" >/dev/null 2>&1; then
    ref="origin/main"
  else
    ref="HEAD"
  fi
fi
if ! resolved=$(git -C "$root" rev-parse --verify "${ref}^{commit}" 2>/dev/null); then
  echo "Unknown revision: $ref" >&2
  exit 2
fi

stage=$(mktemp -d "$install_root/releases/source-XXXXXXXX")
new=""
stopped=0
links_changed=0
units_refreshed=0
unit_dir=""
saved_units="$stage/saved-units"
backups_stopped=0
active_services=()
active_backups=()
systemctl_args=(--user)
if ((${#system_flag[@]})); then systemctl_args=(); fi
migrate_out=""
freed_bytes=0

dir_bytes() {
  python3 - "$1" <<'PY'
import os, sys
total = 0
for dirpath, _, filenames in os.walk(sys.argv[1], followlinks=False):
    for f in filenames:
        try:
            total += os.lstat(os.path.join(dirpath, f)).st_size
        except OSError:
            pass
print(total)
PY
}

# End single quotes, emit a literal apostrophe, then resume single quotes.
shell_quote() {
  printf "'%s'" "${1//\'/\'\\\'\'}"
}

print_rollback() {
  local previous prefix="" scope=""
  previous=$(shell_quote "$old")
  echo "Previous installation: $old"
  printf 'To roll back code: ln -sfn %s %s && ln -sfn %s %s\n' \
    "$previous" "$(shell_quote "$install_root/current")" \
    "$previous" "$(shell_quote "$install_root/venv")"
  if ((${#active_services[@]})); then
    if ((${#system_flag[@]})); then
      prefix="sudo "
      scope=" --system"
    fi
    printf 'Then: %s%s service restart%s --name %s\n' \
      "$prefix" "$(shell_quote "$install_root/current/bin/glm")" "$scope" "$(shell_quote "$name")"
  else
    echo "Then restart any processes started by hand."
  fi
  echo "The notebook keeps its additive migrations. The previous release can read, answer questions and ingest."
  echo "Its doctor reports unknown migrations (exit 1). Its import and restore refuse the newer journal (needs_migration, exit 4 for import)."
  if [[ -n "$new" && "$new" != "$old" && -x "$new/bin/glm" ]]; then
    echo "To replace data, stop writers and use the new release even after code rollback."
    echo "For your encrypted backup, set GLM_ARCHIVE_PASSPHRASE_FILE and run"
    printf "  %s archive import '<SLUG>-<TIMESTAMP>.glma' --into '<SLUG>' --replace --yes-replace '<SLUG>' --with-credentials\n" \
      "$(shell_quote "$new/bin/glm")"
    echo "For a plain backup omit --with-credentials. Restart after restore."
  else
    echo "To restore a backup into an upgraded notebook, upgrade again first."
  fi
}

switch_link() {
  ln -sfn "$1" "$install_root/$2.new" && mv -Tf "$install_root/$2.new" "$install_root/$2"
}

wait_health() {
  "${user_command[@]}" env GLM_CONFIG_DIR="$config" "$1/bin/python" - "$health_seconds" <<'PY'
import asyncio
import sys
from glm.config import Settings
from glm.ops import environment
from glm.ops.service import wait_api
environment.load()
settings = Settings()
asyncio.run(wait_api(settings.host, settings.port, seconds=int(sys.argv[1])))
PY
}

# A failed manager query is not evidence that the unit is stopped.
unit_activity() {
  local state
  if state=$(systemctl "${systemctl_args[@]}" show --property=ActiveState "$1"); then
    case "$state" in
      ActiveState=active|ActiveState=activating|ActiveState=reloading|ActiveState=deactivating|ActiveState=refreshing)
        echo running; return 0 ;;
      ActiveState=inactive|ActiveState=failed|ActiveState=maintenance)
        echo stopped; return 0 ;;
    esac
  fi
  echo "Cannot read ActiveState for $1. Check the systemd manager and bus." >&2
  if ((${#systemctl_args[@]})); then
    echo "Run the upgrade in a login session of the service user or set XDG_RUNTIME_DIR for that user." >&2
  fi
  return 1
}

worker_invocation() {
  local unit="$1" props line active="" sub="" invocation=""
  props=$(systemctl "${systemctl_args[@]}" show \
    --property=ActiveState --property=SubState --property=InvocationID "$unit") || return 1
  while IFS= read -r line; do
    case "$line" in
      ActiveState=*) active="${line#*=}" ;;
      SubState=*) sub="${line#*=}" ;;
      InvocationID=*) invocation="${line#*=}" ;;
    esac
  done <<< "$props"
  [[ "$active" == active && "$sub" == running && -n "$invocation" ]] || return 1
  printf '%s\n' "$invocation"
}

wait_restarted_services() {
  local release="$1" unit api=0 worker="" invocation="" observed
  for unit in "${active_services[@]}"; do
    case "$unit" in
      "$name.service"|"$name-api.service") api=1 ;;
      "$name-worker.service") worker="$unit" ;;
    esac
  done
  if [[ -n "$worker" ]] && ! invocation=$(worker_invocation "$worker"); then
    echo "$worker is not running after restart." >&2
    return 1
  fi
  if ((api)); then wait_health "$release" || return 1; fi
  if [[ -n "$worker" ]]; then
    # Type=simple start is not readiness. Catch an early exit or restart loop;
    # this only attests process liveness, not that the worker can process jobs.
    for _ in 1 2; do
      sleep 1
      if ! observed=$(worker_invocation "$worker") || [[ "$observed" != "$invocation" ]]; then
        echo "$worker stopped or restarted during the liveness check." >&2
        return 1
      fi
    done
  fi
  return 0
}

fail() {
  # Finish every recovery action even if interrupted again or diagnostics fail.
  trap "" HUP INT TERM PIPE
  trap - ERR
  set +e
  if [[ ${1:-} == unit-preflight ]]; then
    echo "Unit preflight failed before any migration or service changes." >&2
  else
    echo "Upgrade did not complete; recovering the previous release." >&2
  fi
  local recovered=1
  if ((links_changed)); then
    local activity
    for unit in "${active_services[@]}"; do
      # Even if the manager stopped answering, still attempt a stop.
      if ! activity=$(unit_activity "$unit"); then
        recovered=0
      elif [[ "$activity" == stopped ]]; then
        continue
      fi
      systemctl "${systemctl_args[@]}" stop "$unit" || recovered=0
    done
    switch_link "$old" current || recovered=0
    switch_link "${old_venv:-$old}" venv || recovered=0
  fi
  if ((units_refreshed)); then
    while IFS= read -r unit; do
      [[ -n "$unit" ]] || continue
      cp -pf "$saved_units/$unit" "$unit_dir/$unit" || recovered=0
    done <<< "$owned"
    systemctl "${systemctl_args[@]}" daemon-reload || recovered=0
  fi
  if ((stopped)); then
    # A failing candidate can exhaust systemd's start limit. The retained
    # release needs a fresh start allowance; never reset unrelated units.
    systemctl "${systemctl_args[@]}" reset-failed "${active_services[@]}" || recovered=0
    systemctl "${systemctl_args[@]}" restart "${active_services[@]}" || recovered=0
    wait_restarted_services "$old" || recovered=0
  fi
  if ((backups_stopped)); then
    systemctl "${systemctl_args[@]}" reset-failed "${active_backups[@]}" || recovered=0
    systemctl "${systemctl_args[@]}" start "${active_backups[@]}" || recovered=0
  fi
  if [[ -n "$migrate_out" ]]; then rm -f "$migrate_out"; fi
  rm -f "$install_root/current.new" "$install_root/venv.new"
  rm -rf "$stage"
  if ((recovered)); then
    if [[ -n "$new" && "$new" != "$old" ]]; then rm -rf "$new"; fi
    if [[ ${1:-} == unit-preflight ]]; then exit 1; fi
    echo "Previous release retained; previously active services and backups restored." >&2
  else
    echo "Automatic recovery failed; inspect systemctl and the retained releases before retrying." >&2
  fi
  print_rollback >&2
  exit 1
}
trap fail ERR HUP INT TERM

git -C "$root" archive "$resolved" | tar -x -C "$stage"
printf '%s\n' "$resolved" > "$stage/REVISION"
if ((${#user_command[@]})); then chown -R "$SUDO_USER" "$stage"; fi
"${user_command[@]}" env PATH="$PATH" GLM_INSTALL_STAGE=1 GLM_STAGE_OUT="$stage/NEW_RELEASE" GLM_INSTALL_ROOT="$install_root" GLM_CONFIG_DIR="$config" "$stage/deploy/install.sh"
if [[ -f "$stage/FREED_BYTES" ]]; then
  freed_bytes=$((freed_bytes + $(cat "$stage/FREED_BYTES")))
fi
new=$(cat "$stage/NEW_RELEASE")

owned=$(GLM_CONFIG_DIR="$config" "$new/bin/python" - "$name" "${#system_flag[@]}" <<'PY'
import sys
from glm.ops import service
installation = service.Installation(sys.argv[1], bool(int(sys.argv[2])))
owned = installation.owned()
# Ask the staged release how it reads the old units before suspending backups.
# Older targets predate PATH preservation. Refresh checks again at activation.
if owned and hasattr(installation, "installed_path"):
    try:
        installation.installed_path(set(owned))
    except service.UnitPathError as exc:
        raise SystemExit(
            f"{exc}. Review the shell PATH before running {installation.reset_path_command()}. "
            "If the installed CLI lacks --reset-path, correct PATH in each managed service unit "
            "before retrying."
        ) from None
print("\n".join(owned))
PY
) || fail unit-preflight
unit_dir=$(GLM_CONFIG_DIR="$config" "$new/bin/python" - "$name" "${#system_flag[@]}" <<'PY'
import sys
from glm.ops.service import Installation
print(Installation(sys.argv[1], bool(int(sys.argv[2]))).directory)
PY
)
if [[ -n "$owned" ]]; then
  mkdir -p "$saved_units"
  while IFS= read -r unit; do
    [[ -n "$unit" ]] || continue
    cp -pf "$unit_dir/$unit" "$saved_units/$unit"
  done <<< "$owned"
fi
while IFS= read -r unit; do
  [[ -n "$unit" ]] || continue
  activity=$(unit_activity "$unit") || fail
  if [[ "$activity" == running ]]; then
    case "$unit" in
      *-backup.service|*-backup.timer) active_backups+=("$unit") ;;
      *.service) active_services+=("$unit") ;;
    esac
  fi
done <<< "$owned"

if ((${#active_backups[@]})); then
  backups_stopped=1
  systemctl "${systemctl_args[@]}" stop "${active_backups[@]}"
fi

if [[ -n "${GLM_UPGRADE_EVENTS_FILE:-}" ]]; then
  echo "migrate" >> "$GLM_UPGRADE_EVENTS_FILE"
fi
migrate_out=$(mktemp)
if "${user_command[@]}" env GLM_CONFIG_DIR="$config" "$new/bin/glm" db migrate --all >"$migrate_out" 2>&1; then
  cat "$migrate_out"
else
  migrate_rc=$?
  cat "$migrate_out" >&2
  echo "Migration failed (exit $migrate_rc); the previous release remains selected." >&2
  fail
fi

# Additive migrations finish before the API/worker are stopped for activation.
if ((${#active_services[@]})); then
  stopped=1
  systemctl "${systemctl_args[@]}" stop "${active_services[@]}"
fi
if [[ -n "${GLM_UPGRADE_EVENTS_FILE:-}" ]]; then
  echo "flip" >> "$GLM_UPGRADE_EVENTS_FILE"
fi
links_changed=1
switch_link "$new" current
switch_link "$new" venv

if [[ -n "$owned" ]]; then
  units_refreshed=1
  if [[ -n "${GLM_UPGRADE_EVENTS_FILE:-}" ]]; then
    echo "refresh" >> "$GLM_UPGRADE_EVENTS_FILE"
  fi
  env PATH="$PATH" GLM_CONFIG_DIR="$config" "$new/bin/glm" service refresh "${system_flag[@]}" --name "$name"
else
  "${user_command[@]}" env GLM_CONFIG_DIR="$config" "$new/bin/glm" service refresh --environment-only
fi

if ((stopped)); then
  systemctl "${systemctl_args[@]}" restart "${active_services[@]}"
  wait_restarted_services "$new"
fi
if ((backups_stopped)); then
  systemctl "${systemctl_args[@]}" start "${active_backups[@]}"
fi
# Post-install diagnostic failures do not roll back a healthy installation.
trap - ERR HUP INT TERM
set +e

if grep -q ': unreachable:' "$migrate_out"; then
  echo "Skipped unreachable notebooks during migration:"
  grep ': unreachable:' "$migrate_out" | sed 's/^/  /'
  echo "When those databases are running again, finish with 'glm db migrate <slug>' or from the web notebook list."
fi
rm -f "$migrate_out" 2>/dev/null || echo "Warning: Could not remove $migrate_out" >&2

report_size=1
for candidate in "$install_root/releases"/source-* "$install_root/releases"/release-*; do
  [[ -e "$candidate" || -L "$candidate" ]] || continue
  resolved_cand=$(readlink -f "$candidate" 2>/dev/null || echo "$candidate")
  if [[ "$resolved_cand" == "$new" || "$resolved_cand" == "$old" ]]; then
    continue
  fi
  if ! candidate_bytes=$(dir_bytes "$candidate" 2>/dev/null); then
    echo "Warning: Could not measure $candidate" >&2
    report_size=0
  fi
  if ! rm -rf "$candidate" 2>/dev/null; then
    echo "Warning: Could not remove $candidate" >&2
  elif ((report_size)); then
    freed_bytes=$((freed_bytes + candidate_bytes))
  fi
done

human_freed=$(python3 - "$freed_bytes" 2>/dev/null <<'PY'
import sys
b = int(sys.argv[1])
if b >= 1024**2:
    print(f"{b / 1024**2:.1f} MiB")
elif b >= 1024:
    print(f"{b / 1024:.1f} KiB")
else:
    print(f"{b} B")
PY
) || {
  echo "Warning: Could not report space freed under $install_root/releases" >&2
  report_size=0
}

if ((stopped)); then
  echo "New release is installed and running."
else
  echo "Release links switched. To use the new release, restart processes started by hand."
fi

doctor_out=$(mktemp)
doctor_rc=0
"${user_command[@]}" env GLM_CONFIG_DIR="$config" "$new/bin/glm" doctor >"$doctor_out" 2>&1 || doctor_rc=$?
# The eight-space continuation belongs only to the preceding check.
awk -v rc="$doctor_rc" '
  !/^        / { show = /^(FAILURE|WARNING) / }
  show && !reported { print "These checks need attention:"; reported = 1 }
  show { print }
  END {
    if (rc && !reported) print "glm doctor exited " rc " without a check result. Run glm doctor for details."
  }
' "$doctor_out"
rm -f "$doctor_out" 2>/dev/null || echo "Warning: Could not remove $doctor_out" >&2
if ((report_size)); then
  echo "Freed $human_freed by removing staged sources and older releases."
fi
echo "Upgrade complete. Previous release retained at $old."
print_rollback
} {upgrade_lock}<&-
