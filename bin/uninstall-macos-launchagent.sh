#!/usr/bin/env bash
# Stop and remove the kickagents macOS LaunchAgent.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This uninstaller is macOS-only." >&2
  exit 1
fi

script_dir="$(cd "$(dirname "$0")" && pwd -P)"
app_dir="$(cd "$script_dir/.." && pwd -P)"
cd "$app_dir"

if [[ -f secrets.env ]]; then
  # shellcheck disable=SC1091
  source ./secrets.env
fi

label="${TG_AGENT_LAUNCHD_LABEL:-com.local.telegram-agent-bot}"
plist="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"

if launchctl print "$domain/$label" >/dev/null 2>&1; then
  launchctl bootout "$domain/$label" >/dev/null 2>&1 || true
  # bootout can return before the job is gone; wait so `./start.sh restart` can bootstrap.
  for _ in $(seq 1 50); do
    launchctl print "$domain/$label" >/dev/null 2>&1 || break
    sleep 0.2
  done
fi

rm -f "$plist"
launchctl bootout "$domain/$label.config" >/dev/null 2>&1 || true   # the secrets.env watcher
rm -f "$HOME/Library/LaunchAgents/$label.config.plist"

echo "Removed LaunchAgent: $label"
echo "Plist removed: $plist"
echo "App directory left intact: $app_dir"
