#!/usr/bin/env bash
# Single control entry point for kickagents.
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -f secrets.env ]]; then
  echo "No secrets.env. Run: cp templates/secrets.env.example secrets.env && chmod 600 secrets.env" >&2
  exit 1
fi

# shellcheck disable=SC1091
source ./secrets.env

label="${TG_AGENT_LAUNCHD_LABEL:-com.local.telegram-agent-bot}"
domain="gui/$(id -u)"
bot_pid=""
menu_bar_pid=""
# Linux: the systemd user unit that install.sh writes
linux_unit="kickagents.service"
linux_unit_file="$HOME/.config/systemd/user/$linux_unit"

usage() {
  cat <<EOF
Usage: ./start.sh [mode]

Modes:
  ask, menu            Show an interactive menu
  terminal, foreground Run in this terminal; closing the window stops the bot
  daemon, background   Install/start macOS LaunchAgent; terminal can close
  stop                 Stop and remove the macOS LaunchAgent
  restart              Reinstall/restart the macOS LaunchAgent
  status               Show macOS LaunchAgent status

Default comes from TG_AGENT_START_MODE in secrets.env. If unset, default is ask.
EOF
  if [[ "$(uname -s)" != "Darwin" ]]; then
    cat <<EOF

On Linux, daemon/stop/restart/status use the systemd user service $linux_unit
that install.sh sets up (the unit itself runs ./start.sh service: the bot in place of this
shell). Without systemd (containers, WSL) they run the bot in the
background under bin/supervise.py instead (logs in logs/, no start at login).
EOF
  fi
}

set_start_mode() {
  local mode="$1" tmp
  tmp="$(mktemp "${TMPDIR:-/tmp}/tg-agent-env.XXXXXX")"
  if grep -q '^export TG_AGENT_START_MODE=' secrets.env; then
    sed "s|^export TG_AGENT_START_MODE=.*|export TG_AGENT_START_MODE=\"$mode\"|" secrets.env > "$tmp"
  else
    cat secrets.env > "$tmp"
    printf '\nexport TG_AGENT_START_MODE="%s"\n' "$mode" >> "$tmp"
  fi
  mv "$tmp" secrets.env
  echo "Saved TG_AGENT_START_MODE=\"$mode\" in secrets.env"
}

maybe_remember_mode() {
  local mode="$1" answer
  [[ -t 0 ]] || return 0
  printf "Remember this as the default? [y/N] "
  read -r answer || return 0
  case "$answer" in
    y|Y|yes|YES) set_start_mode "$mode" ;;
  esac
}

start_menu_bar() {
  [[ "$(uname -s)" == "Darwin" ]] || return 0
  case "${TG_AGENT_MENU_BAR:-auto}" in
    0|false|False|no|No|off|Off) return 0 ;;
  esac
  # the kickagents app (bin/build-macos-app.sh) replaces the bare icon: open it in the
  # background; it follows the bot by itself, so it is not stopped with this process
  local app="${KICKAGENTS_APP_PATH:-$HOME/Applications/kickagents.app}"
  if [[ -d "$app" ]]; then
    open -g -a "$app" --args --background >/dev/null 2>&1 && return 0
  fi
  command -v swift >/dev/null 2>&1 || return 0
  local swift_cache="${TMPDIR:-/tmp}/telegram-agent-bot-swift-cache"
  mkdir -p "$swift_cache" 2>/dev/null || true
  CLANG_MODULE_CACHE_PATH="$swift_cache" swift ./bin/macos-menu-bar.swift "$bot_pid" >/dev/null 2>>launchd.err &
  menu_bar_pid="$!"
}

cleanup() {
  if [[ -n "$bot_pid" ]]; then
    kill "$bot_pid" 2>/dev/null || true
    wait "$bot_pid" 2>/dev/null || true
  fi
  if [[ -n "$menu_bar_pid" ]]; then
    kill "$menu_bar_pid" 2>/dev/null || true
  fi
}

# crashguard says "stay stopped": exit 0, which KeepAlive {SuccessfulExit: false} leaves
# alone. With TG_AGENT_LAUNCHD_KEEPALIVE=1 (KeepAlive true) launchd would start it again
# every 10 s, so the job is unloaded instead; the plist stays and loads at the next login,
# and the secrets.env watcher loads it again after a fix.
launchd_stay_stopped() {
  if [[ "${KICKAGENTS_LAUNCHD_KEEPALIVE:-}" == always ]]; then
    # in the foreground: a backgrounded launchctl dies with the job's process group before
    # its request is sent (the bootout stops this script, as intended)
    launchctl bootout "$domain/$label" >/dev/null 2>&1 || true
  fi
  exit 0
}

stop_foreground() {
  cleanup
  exit 143
}

run_foreground() {
  trap cleanup EXIT
  trap stop_foreground INT TERM

  local status=0
  # under launchd (the plist sets KICKAGENTS_SUPERVISOR): crashguard decides about pauses
  # and stops (see agentbot/crashguard.py); a terminal run is the owner watching it
  local guarded=""
  [[ -n "${KICKAGENTS_SUPERVISOR:-}" ]] && guarded=1
  # only its answer 3 keeps the bot stopped: if crashguard itself fails, the bot still runs
  if [[ -n "$guarded" ]]; then
    python3 bin/crashguard.py before-start || [[ $? -ne 3 ]] || launchd_stay_stopped
  fi
  python3 bin/bot.py &
  bot_pid="$!"
  start_menu_bar
  wait "$bot_pid" || status=$?
  bot_pid=""
  # stopped on purpose (menu bar "Quit kickagents" sends SIGTERM): a clean exit, so
  # launchd does not start it again; a crash or a requested restart (75) is not clean
  if [[ "$status" -eq 143 ]]; then
    status=0
  fi
  if [[ -n "$guarded" ]]; then   # a wrong setting, a rejected token, gave up: no restart
    python3 bin/crashguard.py after-exit "$status" || [[ $? -ne 3 ]] || launchd_stay_stopped
  fi
  exit "$status"
}

# The systemd unit from install.sh runs `./start.sh service`: the bot replaces this shell
# and becomes the service's main process. With `terminal` start.sh was the main process,
# and KillMode=process (agents survive a restart) meant that a killed start.sh left its bot
# running unsupervised while systemd started a second one on the same token.
run_service() {
  # crashguard waits out the pause after a crash in this very process and then becomes the
  # bot (exec), or exits 0 to stay stopped (systemd's Restart=on-failure leaves a clean
  # exit). ExecStopPost runs `./start.sh after-exit`. If crashguard cannot even answer a
  # ping, the bot runs without it.
  if python3 bin/crashguard.py ping >/dev/null 2>&1; then
    exec python3 bin/crashguard.py exec-bot python3 bin/bot.py
  fi
  exec python3 bin/bot.py
}

# ExecStopPost of the systemd unit: how the bot ended (EXIT_CODE/EXIT_STATUS from systemd)
service_after_exit() {
  python3 bin/crashguard.py after-exit systemd || true
}

# secrets.env changed (the kickagents-config path unit, the launchd config watcher):
# start the bot again if a wrong setting or a rejected token had stopped it
config_changed() {
  python3 bin/crashguard.py config-changed >/dev/null 2>&1 || return 0
  if [[ "$(uname -s)" == "Darwin" ]]; then
    if ! launchctl print "$domain/$label" >/dev/null 2>&1; then   # unloaded (KeepAlive true)
      launchctl bootstrap "$domain" "$HOME/Library/LaunchAgents/$label.plist" >/dev/null 2>&1 || true
    fi
    launchctl kickstart "$domain/$label" >/dev/null 2>&1 || true
  else
    systemctl --user start --no-block "$linux_unit" || true
  fi
}

# the owner starts it by hand: forget earlier crashes and crashguard's stops
fresh_start() {
  python3 bin/crashguard.py clear 2>/dev/null || true
}

# --- Linux ------------------------------------------------------------------------
# With a systemd user manager and the unit from install.sh: systemctl --user. Without
# one (containers, WSL, some distros): bin/supervise.py in the background, found again
# through its lock and pid file in logs/.

linux_use_systemd() {
  command -v systemctl >/dev/null 2>&1 || return 1
  systemctl --user show-environment >/dev/null 2>&1 || return 1
  [[ -f "$linux_unit_file" ]]
}

linux_supervisor_pid() {
  python3 bin/supervise.py --status 2>/dev/null
}

linux_daemon_start() {
  local pid _
  if linux_use_systemd; then
    systemctl --user start "$linux_unit"
    echo "Started the systemd user service $linux_unit (logs: journalctl --user -u kickagents -f)"
    return 0
  fi
  if pid="$(linux_supervisor_pid)"; then
    echo "kickagents is already running in the background (pid $pid). Logs: $PWD/logs"
    return 0
  fi
  mkdir -p logs
  nohup python3 bin/supervise.py --detach >/dev/null 2>&1 </dev/null &
  for _ in $(seq 1 50); do
    if pid="$(linux_supervisor_pid)"; then
      echo "kickagents is running in the background (pid $pid, no systemd). Logs: $PWD/logs"
      echo "It does not start again after a reboot. Stop it: ./start.sh stop"
      return 0
    fi
    sleep 0.1
  done
  echo "kickagents did not start. See $PWD/logs/bot.err.log" >&2
  return 1
}

linux_daemon_stop() {
  if linux_use_systemd; then
    systemctl --user stop "$linux_unit"
    echo "Stopped the systemd user service $linux_unit (it starts again at the next login; start it now: ./start.sh daemon)"
    return 0
  fi
  if python3 bin/supervise.py --stop; then
    echo "kickagents stopped."
  else
    echo "kickagents is not running."
  fi
}

linux_daemon_restart() {
  if linux_use_systemd; then
    systemctl --user restart "$linux_unit"
    echo "Restarted the systemd user service $linux_unit"
    return 0
  fi
  python3 bin/supervise.py --stop || true
  linux_daemon_start
}

linux_daemon_status() {
  local pid
  if linux_use_systemd; then
    # exit 3 means "not running": that is still a status report, not a failure
    systemctl --user --no-pager status "$linux_unit" || true
    echo "Logs: journalctl --user -u kickagents -f"
    return 0
  fi
  if pid="$(linux_supervisor_pid)"; then
    echo "kickagents is running in the background (pid $pid, no systemd). Logs: $PWD/logs"
  else
    echo "kickagents is not running. Start it: ./start.sh daemon (or ./start.sh terminal)"
  fi
}

# --- macOS: the launchd LaunchAgent. Anything else goes to the Linux functions above ---

run_daemon() {
  fresh_start
  if [[ "$(uname -s)" != "Darwin" ]]; then
    linux_daemon_start
    return
  fi
  bash bin/install-macos-launchagent.sh
}

stop_daemon() {
  fresh_start                    # stopped by the owner: no crashguard stop may restart it later
  if [[ "$(uname -s)" != "Darwin" ]]; then
    linux_daemon_stop
    return
  fi
  bash bin/uninstall-macos-launchagent.sh
}

restart_daemon() {
  fresh_start
  if [[ "$(uname -s)" != "Darwin" ]]; then
    linux_daemon_restart
    return
  fi
  stop_daemon || true
  run_daemon
}

daemon_status() {
  python3 bin/crashguard.py status 2>/dev/null || true   # why it stays stopped, if it does
  if [[ "$(uname -s)" != "Darwin" ]]; then
    linux_daemon_status
    return
  fi
  if launchctl print "$domain/$label" >/dev/null 2>&1; then
    echo "LaunchAgent is loaded: $label"
    launchctl print "$domain/$label" | sed -n '1,25p'
  else
    echo "LaunchAgent is not loaded: $label"
  fi
}

interactive_menu() {
  if [[ ! -t 0 ]]; then
    echo "No interactive terminal. Running in terminal mode." >&2
    run_foreground
  fi

  cat <<EOF
kickagents

1. Run in this terminal
2. Run as background daemon
3. Stop background daemon
4. Restart background daemon
5. Show daemon status
6. Quit
EOF
  printf "Choose an option [1-6]: "

  local choice
  read -r choice
  case "$choice" in
    1) maybe_remember_mode "terminal"; run_foreground ;;
    2) maybe_remember_mode "daemon"; run_daemon ;;
    3) stop_daemon ;;
    4) restart_daemon ;;
    5) daemon_status ;;
    6) exit 0 ;;
    *) echo "Unknown option: $choice" >&2; exit 2 ;;
  esac
}

mode="${1:-${TG_AGENT_START_MODE:-ask}}"
case "$mode" in
  -h|--help|help) usage ;;
  ask|menu|interactive|--ask|--menu) interactive_menu ;;
  terminal|foreground|session|--terminal|--foreground) run_foreground ;;
  service|--service) run_service ;;
  after-exit) service_after_exit ;;
  config-changed) config_changed ;;
  daemon|background|launchd|--daemon|--background) run_daemon ;;
  stop|--stop) stop_daemon ;;
  restart|--restart) restart_daemon ;;
  status|--status) daemon_status ;;
  remember-terminal|--remember-terminal) set_start_mode "terminal" ;;
  remember-daemon|--remember-daemon) set_start_mode "daemon" ;;
  remember-ask|--remember-ask) set_start_mode "ask" ;;
  *) echo "Unknown mode: $mode" >&2; usage >&2; exit 2 ;;
esac
