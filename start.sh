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

stop_foreground() {
  cleanup
  exit 143
}

run_foreground() {
  trap cleanup EXIT
  trap stop_foreground INT TERM

  local status=0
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
  exit "$status"
}

run_daemon() {
  bash bin/install-macos-launchagent.sh
}

stop_daemon() {
  bash bin/uninstall-macos-launchagent.sh
}

restart_daemon() {
  stop_daemon || true
  run_daemon
}

daemon_status() {
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Daemon status is macOS launchd-only."
    return 1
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
  daemon|background|launchd|--daemon|--background) run_daemon ;;
  stop|--stop) stop_daemon ;;
  restart|--restart) restart_daemon ;;
  status|--status) daemon_status ;;
  remember-terminal|--remember-terminal) set_start_mode "terminal" ;;
  remember-daemon|--remember-daemon) set_start_mode "daemon" ;;
  remember-ask|--remember-ask) set_start_mode "ask" ;;
  *) echo "Unknown mode: $mode" >&2; usage >&2; exit 2 ;;
esac
