#!/usr/bin/env bash
# Install and start kickagents as a macOS LaunchAgent.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This installer is macOS-only. Use systemd/tmux/screen on Linux." >&2
  exit 1
fi

script_dir="$(cd "$(dirname "$0")" && pwd -P)"
app_dir="$(cd "$script_dir/.." && pwd -P)"
cd "$app_dir"

if [[ ! -f secrets.env ]]; then
  echo "No secrets.env. Run: cp templates/secrets.env.example secrets.env && chmod 600 secrets.env" >&2
  exit 1
fi

# shellcheck disable=SC1091
source ./secrets.env

label="${TG_AGENT_LAUNCHD_LABEL:-com.local.telegram-agent-bot}"
plist_dir="$HOME/Library/LaunchAgents"
plist="$plist_dir/$label.plist"
domain="gui/$(id -u)"
launchd_path="${TG_AGENT_LAUNCHD_PATH:-$PATH}"
# auto (default): start again after a crash or a requested restart (exit 75 after a Pro
# update), not after a clean stop. 1: always keep running. 0: never restart.
keep_alive="${TG_AGENT_LAUNCHD_KEEPALIVE:-auto}"

xml_escape() {
  printf '%s' "$1" \
    | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/"/\&quot;/g'
}

# what Pro's "Restart now" reads (KICKAGENTS_SUPERVISOR): does exit 75 bring the bot back?
supervisor_mode() {
  case "$1" in
    0|false|False|no|No|off|Off) echo "once" ;;
    *) echo "restart" ;;
  esac
}

# what start.sh does when crashguard keeps the bot stopped (see launchd_stay_stopped)
keep_alive_kind() {
  case "$1" in
    1|true|True|yes|Yes|on|On) echo "always" ;;
    0|false|False|no|No|off|Off) echo "never" ;;
    *) echo "auto" ;;
  esac
}

keep_alive_xml() {
  case "$1" in
    1|true|True|yes|Yes|on|On) echo "<true/>" ;;
    0|false|False|no|No|off|Off) echo "<false/>" ;;
    *) printf '<dict>\n        <key>SuccessfulExit</key>\n        <false/>\n    </dict>\n' ;;
  esac
}

mkdir -p "$plist_dir"

# A loaded agent is unloaded first (this stops the running bot), so that a re-install or
# `./start.sh restart` always runs the current code and plist. bootout can return before
# the job is gone; bootstrapping too early fails with "Input/output error", so wait.
was_loaded=0
if launchctl print "$domain/$label" >/dev/null 2>&1; then
  was_loaded=1
  launchctl bootout "$domain/$label" >/dev/null 2>&1 || true
  for _ in $(seq 1 50); do
    launchctl print "$domain/$label" >/dev/null 2>&1 || break
    sleep 0.2
  done
fi

cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$(xml_escape "$label")</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$(xml_escape "$app_dir/start.sh")</string>
        <string>--foreground</string>
    </array>

    <key>WorkingDirectory</key>
    <string>$(xml_escape "$app_dir")</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$(xml_escape "$launchd_path")</string>
        <key>KICKAGENTS_SUPERVISOR</key>
        <string>$(supervisor_mode "$keep_alive")</string>
        <key>KICKAGENTS_LAUNCHD_KEEPALIVE</key>
        <string>$(keep_alive_kind "$keep_alive")</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    $(keep_alive_xml "$keep_alive")
    <key>ThrottleInterval</key>
    <integer>10</integer>

    <key>StandardOutPath</key>
    <string>$(xml_escape "$app_dir/launchd.out")</string>
    <key>StandardErrorPath</key>
    <string>$(xml_escape "$app_dir/launchd.err")</string>
</dict>
</plist>
PLIST

# A second, tiny agent watches secrets.env: when a wrong setting or a rejected token had
# stopped the bot (agentbot/crashguard.py), fixing secrets.env starts it again. While the
# bot runs, or after Quit, it does nothing (crashguard decides).
config_label="$label.config"
config_plist="$plist_dir/$config_label.plist"
launchctl bootout "$domain/$config_label" >/dev/null 2>&1 || true
cat > "$config_plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$(xml_escape "$config_label")</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$(xml_escape "$app_dir/start.sh")</string>
        <string>config-changed</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$(xml_escape "$app_dir")</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$(xml_escape "$launchd_path")</string>
    </dict>
    <key>WatchPaths</key>
    <array>
        <string>$(xml_escape "$app_dir/secrets.env")</string>
    </array>
    <key>StandardErrorPath</key>
    <string>$(xml_escape "$app_dir/launchd.err")</string>
</dict>
</plist>
PLIST
launchctl bootstrap "$domain" "$config_plist" >/dev/null 2>&1 || true
python3 "$app_dir/bin/crashguard.py" clear || true     # an install or start is a fresh start

# RunAtLoad starts the bot once here. kickstart without -k only starts it if it is not
# running yet; -k would kill the instance bootstrap just started and start it a second time.
launchctl bootstrap "$domain" "$plist"
launchctl kickstart "$domain/$label" >/dev/null 2>&1 || true

# install.sh reads the first word of this line.
if [[ "$was_loaded" -eq 1 ]]; then
  echo "Restarted LaunchAgent: $label"
else
  echo "Installed LaunchAgent: $label"
fi
echo "Plist: $plist"
echo "Stop and remove: $app_dir/start.sh stop"
