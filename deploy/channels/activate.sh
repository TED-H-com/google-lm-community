#!/usr/bin/env bash
# Activate one already configured account. Credentials never appear in arguments.
set -Eeuo pipefail
if (($# != 3)); then
  echo 'Usage: deploy/channels/activate.sh ACCOUNT NOTEBOOK CHAT_ID' >&2
  exit 2
fi
account=$1; notebook=$2; chat=$3
[[ "$account" =~ ^[A-Za-z0-9_-]{1,80}$ ]] || { echo 'Invalid account name' >&2; exit 2; }
[[ -n "$notebook" && -n "$chat" ]] || { echo 'Notebook and chat ID required' >&2; exit 2; }
[[ ${GLM_CONFIG_DIR:-$HOME/.config/google-lm} = "$HOME/.config/google-lm" ]] || {
  echo 'This user-service helper requires the default config directory.' >&2; exit 2;
}
glm_bin="$HOME/.local/bin/glm"
root=$(cd "$(dirname "$0")" && pwd)
unit_dir="$HOME/.config/systemd/user"
unit="$unit_dir/google-lm-channel@.service"
[[ -x "$glm_bin" ]] || { echo 'Install google-lm first.' >&2; exit 1; }
systemctl --user is-active --quiet google-lm.service || {
  echo 'This helper requires the active google-lm user service; see CHANNELS.md for other layouts.' >&2
  exit 1
}
if [[ -e "$unit" || -L "$unit" ]]; then
  if [[ -L "$unit" ]] || ! cmp -s "$root/google-lm-channel@.service" "$unit"; then
    echo 'Existing channel service differs; review it before installation.' >&2; exit 1;
  fi
fi
accounts=$("$glm_bin" channel accounts)
selected=$(python3 -c '
import json,sys
name=sys.argv[1]
accounts=json.load(sys.stdin)
matches=[x for x in accounts if x["name"]==name]
if len(matches)!=1: sys.exit("Configure exactly one matching account first")
print(matches[0]["channel"], matches[0]["mode"])
' "$account" <<<"$accounts")
read -r channel mode <<<"$selected"
if [[ "$channel" = discord && "$mode" = gateway ]]; then
  # The REST check works without the optional gateway. Check the same release
  # as the service, before binding a chat or restarting any units.
  release_bin=$(dirname "$(readlink -f "$glm_bin")")
  "$release_bin/python" -I -c 'from discord import app_commands' >/dev/null 2>&1 || {
    echo 'Install the discord extra in the google-lm release before enabling the gateway.' >&2
    exit 1
  }
fi
"$glm_bin" channel check --account "$account"
"$glm_bin" channel bind "$notebook" --account "$account" --chat "$chat" --role reader > /dev/null
# Existing API/worker processes must reload newly supplied environment secrets.
"$glm_bin" service restart --name google-lm
if [[ "$mode" = polling || "$mode" = gateway ]]; then
  mkdir -p "$unit_dir"
  install -m 0644 "$root/google-lm-channel@.service" "$unit"
  systemctl --user daemon-reload
  systemctl --user enable --now "google-lm-channel@$account.service"
  systemctl --user is-active --quiet "google-lm-channel@$account.service"
  echo 'Channel runner enabled; the selected chat has reader access.'
else
  echo 'Chat bound with reader access. The running API receives webhooks at /channels/PLATFORM/ACCOUNT.'
  echo 'Configure the platform HTTPS webhook URL; use glm channel check --chat for an explicit send test.'
fi
