#!/usr/bin/env bash
# kickagents installer: checks the machine, connects your Telegram bot, starts the service.
# The rest of the setup (owner, agent, folders) happens in Telegram.
#
#   ./install.sh              interactive install
#   ./install.sh --no-start   configure only, do not start the bot
#   ./install.sh --brand      only (re)apply the kickagents name, avatar, texts and menu
#   ./install.sh --no-brand   leave the bot's name, avatar and texts as they are
#                             (same as KICKAGENTS_NO_BRAND=1)
set -euo pipefail
cd "$(dirname "$0")"
APP_DIR="$(pwd -P)"

start_bot=1
brand_only=0
no_brand="${KICKAGENTS_NO_BRAND:-0}"
for arg in "$@"; do
  case "$arg" in
    --no-start) start_bot=0 ;;
    --brand) brand_only=1 ;;
    --no-brand) no_brand=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
fail() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
helper() { python3 bin/setup_helper.py "$@"; }

# Branding of the owner's bot, applied without asking (change it later in BotFather).
# The token goes through stdin, never argv. Failures are warnings, never fatal.
brand_bot() {
  helper get TG_BOT_TOKEN | helper brand | while IFS= read -r line; do
    case "$line" in
      "ok "*) ok "Bot ${line#ok }: set" ;;
      *) warn "Bot ${line#warn }" ;;
    esac
  done
  return 0
}

bold "kickagents installer"
echo

# --- 1. Python ---------------------------------------------------------------
bold "1/4 Checking the machine"
if ! command -v python3 >/dev/null 2>&1; then
  fail "python3 not found."
  if [[ "$(uname -s)" == "Darwin" ]]; then
    echo "    Install it with: xcode-select --install   (or: brew install python)"
  else
    echo "    Install it with your package manager, e.g.: sudo apt install python3"
  fi
  exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  fail "Python 3.9+ is required, found $(python3 -V 2>&1)."
  exit 1
fi
ok "$(python3 -V 2>&1)"

# --- 2. Agent CLIs -----------------------------------------------------------
found_agents=0
check_agent() {
  local label="$1" bin="$2" hint="$3" path
  path="$(command -v "$bin" 2>/dev/null || true)"
  [[ -z "$path" && -x "$HOME/.local/bin/$bin" ]] && path="$HOME/.local/bin/$bin"
  if [[ -n "$path" ]]; then
    ok "$label: $path"
    found_agents=$((found_agents + 1))
  else
    warn "$label not found ($hint)"
  fi
}
check_agent "Claude Code" claude "https://claude.com/claude-code"
check_agent "Cursor" cursor-agent "https://cursor.com/cli"
check_agent "Codex" codex "https://developers.openai.com/codex/cli"
if [[ "$found_agents" -eq 0 && "$brand_only" -eq 0 ]]; then
  fail "No agent CLI found. Install and log in to at least one, then run ./install.sh again."
  exit 1
fi
echo "    Make sure each agent is logged in on this computer (claude / cursor-agent login / codex login)."
echo

# --- 3. Telegram bot ---------------------------------------------------------
bold "2/4 Connecting your Telegram bot"
if [[ ! -f secrets.env ]]; then
  cp templates/secrets.env.example secrets.env
fi
chmod 600 secrets.env

username=""
new_token=0
# check_token TOKEN: asks Telegram (getMe) about TOKEN and sets $username.
# Returns 0 if the token works, 1 if Telegram rejected it. While Telegram cannot be reached
# (helper exit 3: DNS, connection, timeout, proxy, 5xx) it waits for Enter and retries the
# same token, so a good token never has to be typed again. The token goes through stdin
# (printf is a shell builtin), never argv.
check_token() {
  local out rc
  while :; do
    rc=0
    out="$(printf '%s' "$1" | helper bot-username)" || rc=$?
    case "$rc" in
      0) username="$out"; return 0 ;;
      3)
        fail "Could not reach Telegram (network problem${out:+: $out})."
        echo "    Check your connection or proxy (HTTPS_PROXY), then try again."
        printf "    Press Enter to retry with the same token (Ctrl+C to quit): "
        IFS= read -r _ || { echo; exit 1; }
        ;;
      *) username=""; return 1 ;;
    esac
  done
}
current="$(helper get TG_BOT_TOKEN)"
if [[ -n "$current" ]]; then
  if check_token "$current"; then
    ok "Using your bot @$username (already in secrets.env)"
  else
    warn "Telegram rejected the token in secrets.env; let's set a new one."
  fi
fi
unset current
while [[ -z "$username" ]]; do
  cat <<'EOF'
    Create your own bot (2 minutes, it stays yours):
      1. Open Telegram and message @BotFather
      2. Send /newbot, choose a name and a username ending in "bot"
      3. Copy the token it gives you (looks like 123456789:AA...)
EOF
  printf "    Paste the bot token (input is hidden): "
  IFS= read -rs token || exit 1
  echo
  if check_token "$token"; then
    printf '%s' "$token" | helper set TG_BOT_TOKEN
    new_token=1
    ok "Connected to @$username"
  else
    fail "Telegram did not accept this token. Check it and try again."
  fi
  unset token
done
if [[ "$brand_only" -eq 1 ]] || [[ "$new_token" -eq 1 && "$no_brand" != "1" ]]; then
  brand_bot || true
fi
echo
if [[ "$brand_only" -eq 1 ]]; then
  exit 0
fi

# --- 4. Pairing code ---------------------------------------------------------
bold "3/4 Preparing the pairing link"
owner="$(helper get TG_ALLOWED_USER_IDS)"
code=""
if [[ -n "$owner" ]]; then
  ok "Owner already set (TG_ALLOWED_USER_IDS). Skipping pairing."
else
  code="$(helper get TG_AGENT_SETUP_CODE)"
  if [[ -z "$code" ]]; then
    code="$(helper new-code)"
    printf '%s' "$code" | helper set TG_AGENT_SETUP_CODE
  fi
  ok "One-time pairing code saved"
fi
echo

# --- 5. Start ----------------------------------------------------------------
bold "4/4 Starting the bot"
if [[ "$start_bot" -eq 0 ]]; then
  warn "Not started (--no-start). Run ./start.sh when ready."
elif [[ "$(uname -s)" == "Darwin" ]]; then
  printf '%s' "daemon" | helper set TG_AGENT_START_MODE
  # the macOS app (status, logs, setup): built here, so it is not quarantined. Best effort.
  if [[ "${KICKAGENTS_APP:-1}" != "0" ]] && command -v swiftc >/dev/null 2>&1; then
    if app_path="$(bash bin/build-macos-app.sh 2>/dev/null | tail -n 1)" && [[ -d "$app_path" ]]; then
      ok "App: $app_path (status, logs and settings; the bot runs without it too)"
    else
      warn "Could not build the kickagents app; the bot works without it."
    fi
  fi
  # The LaunchAgent script unloads a loaded agent first, so a re-install runs the new code.
  launchd_out="$(bash bin/install-macos-launchagent.sh)"
  if [[ "$launchd_out" == Restarted* ]]; then
    ok "Restarted with the current code; runs in the background and at every login (stop: ./start.sh stop)"
  else
    ok "Running in the background and at every login (stop: ./start.sh stop)"
  fi
elif command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  # (a systemctl without a running user manager, as in many containers and WSL, is skipped)
  case "$APP_DIR" in
    *$'\n'*) fail "The install folder name contains a line break; systemd cannot use it. Move it."; exit 1 ;;
  esac
  unit_dir="$HOME/.config/systemd/user"
  mkdir -p "$unit_dir"
  # systemd starts user services with a bare PATH, without ~/.local/bin where the Claude and
  # Cursor installers put their CLIs: give the service this shell's PATH plus ~/.local/bin.
  # `%` is a systemd specifier, so it is doubled; quotes and backslashes are escaped.
  unit_path="$PATH"
  case ":$unit_path:" in *":$HOME/.local/bin:"*) ;; *) unit_path="$HOME/.local/bin:$unit_path" ;; esac
  unit_path="${unit_path//\\/\\\\}"
  unit_path="${unit_path//\"/\\\"}"
  unit_path="${unit_path//%/%%}"
  # The install folder may hold spaces or special characters, and the two settings quote
  # differently (systemd.syntax, systemd.exec, systemd.service):
  # - WorkingDirectory= takes the rest of the line as the path, without quote removal, so
  #   it is written bare; only the `%` specifier is doubled.
  # - ExecStart= splits on spaces and unquotes, so the script path is double-quoted with
  #   `\` and `"` escaped, `%` doubled, and `$` doubled (it would expand a variable).
  unit_workdir="${APP_DIR//%/%%}"
  unit_start="$APP_DIR/start.sh"
  unit_start="${unit_start//\\/\\\\}"
  unit_start="${unit_start//\"/\\\"}"
  unit_start="${unit_start//%/%%}"
  unit_start="${unit_start//\$/\$\$}"
  cat > "$unit_dir/kickagents.service" <<UNIT
[Unit]
Description=kickagents Telegram bot
After=network-online.target

[Service]
WorkingDirectory=$unit_workdir
Environment="PATH=$unit_path"
# Restart=on-failure starts it again after exit 75 (Pro's "Restart now")
Environment="KICKAGENTS_SUPERVISOR=restart"
# "service": the bot itself is the main process, so a killed start.sh cannot leave a
# second, unsupervised bot behind (CORE-E2E-28)
ExecStart=/bin/bash "$unit_start" service
# a stop by SIGTERM is clean; 143 is how a shell in between would report it
SuccessExitStatus=143
# stop/restart end only the bot: agents that are still working keep running and may
# finish, as on macOS (the default would end the whole control group)
KillMode=process
Restart=on-failure
RestartSec=10
# a wrong setting (78), a rejected token (77), another copy (76): restarting cannot help
# (agentbot/crashguard.py tells the owner; kickagents-config.path starts it again when
# secrets.env changes). Pauses after other crashes grow in crashguard, which also stops
# after 8 crashes in a row instead of restarting forever.
RestartPreventExitStatus=76 77 78
ExecStopPost=/bin/bash "$unit_start" after-exit

[Install]
WantedBy=default.target
UNIT
  cat > "$unit_dir/kickagents-config.path" <<UNIT
[Unit]
Description=kickagents: start again after secrets.env was fixed

[Path]
PathModified=$unit_workdir/secrets.env
Unit=kickagents-config.service

[Install]
WantedBy=default.target
UNIT
  cat > "$unit_dir/kickagents-config.service" <<UNIT
[Unit]
Description=kickagents: secrets.env changed

[Service]
Type=oneshot
WorkingDirectory=$unit_workdir
Environment="PATH=$unit_path"
ExecStart=/bin/bash "$unit_start" config-changed
UNIT
  python3 bin/crashguard.py clear || true          # an install is a fresh start
  # `enable --now` does not restart a running service, so a re-install would keep the old
  # code running. Restart only if it was already active; a fresh install starts it once.
  was_active=0
  systemctl --user is-active --quiet kickagents.service && was_active=1
  systemctl --user daemon-reload
  systemctl --user enable --now kickagents-config.path >/dev/null 2>&1 || true
  if [[ "$was_active" -eq 1 ]]; then
    systemctl --user enable kickagents.service
    systemctl --user restart kickagents.service
    ok "Restarted the systemd user service with the current code (logs: journalctl --user -u kickagents -f)"
  else
    systemctl --user enable --now kickagents.service
    ok "Running as a systemd user service (logs: journalctl --user -u kickagents -f)"
  fi
  echo "    To keep it running after you log out: sudo loginctl enable-linger ${USER:-$(id -un)}"
else
  warn "No launchd or systemd user service found (a container or WSL?)."
  echo "    Start it in the background: ./start.sh daemon (not again after a reboot),"
  echo "    or run ./start.sh terminal inside tmux or screen."
fi
echo

if [[ -n "$code" ]]; then
  bold "Last step: open this link on your phone and press Start"
  echo
  echo "    https://t.me/$username?start=$code"
  echo
  echo "    The first account that opens it becomes the bot's only owner."
  echo "    Then pick your agent and project folders right in Telegram."
else
  bold "Done. Message @$username in Telegram."
fi
