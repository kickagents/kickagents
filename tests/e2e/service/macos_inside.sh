#!/usr/bin/env bash
# The service-manager tier on macOS (CORE-E2E-29, 32): the real launchd, a real kill -9.
# Run it INSIDE a macOS VM or as a dedicated test user that is logged in to the desktop
# (launchd's gui/<uid> domain needs a GUI login), never in your own account: it installs a
# LaunchAgent. It refuses to run unless KICKAGENTS_SERVICE_VM=1.
#
#   KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh install-and-crash
#   KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh guard
#   (log out and in again, or reboot)
#   KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh after-login
#   KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh uninstall
#
# It installs this checkout into ~/kickagents-e2e under its own launchd label, so a real
# install of the same user is not touched. The bot talks to the fake Bot API
# (fake_bot_api.py, started in the background) and runs a fake claude CLI: no network,
# no tokens.
set -euo pipefail
[[ "$(uname -s)" == Darwin ]] || { echo "macOS only" >&2; exit 2; }
[[ "${KICKAGENTS_SERVICE_VM:-}" == 1 ]] || {
  echo "refusing to run: this installs a LaunchAgent. Use a macOS VM or a test user and set KICKAGENTS_SERVICE_VM=1" >&2
  exit 2
}
cd "$(dirname "$0")/../../.."
SRC="$PWD"
DIR="$HOME/kickagents-e2e"
LABEL="com.kickagents.e2e"
DOMAIN="gui/$(id -u)"
OWNER=4242
API="http://127.0.0.1:18081"
TOKEN="4242:SERVICE-TIER-FAKE-TOKEN"
WORK="$HOME/.kickagents-e2e-service"
FAKEBIN="$WORK/bin"
mkdir -p "$WORK" "$FAKEBIN"

say() { printf '\n== %s\n' "$*"; }
ok() { printf '  ok: %s\n' "$*"; }
die() { printf '  FAIL: %s\n' "$*" >&2; exit 1; }
ctl() { /usr/bin/python3 "$SRC/tests/e2e/service/fake_bot_api.py" ctl "$@"; }
wait_until() {   # wait_until SECONDS CMD...: poll every 0.2 s
  local deadline=$(( $(date +%s) + $1 )); shift
  until "$@" >/dev/null 2>&1; do
    (( $(date +%s) < deadline )) || return 1
    sleep 0.2
  done
}
loaded() { launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; }
not_loaded() { ! loaded; }
main_pid() { launchctl print "$DOMAIN/$LABEL" 2>/dev/null | awk '/^\tpid = /{print $3; exit}'; }
bot_pids() { pgrep -f "$DIR/bin/bot.py|bin/bot.py" | while read -r p; do
  [[ "$(lsof -a -p "$p" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" == "$DIR" ]] && echo "$p"; done || true; }
new_main() { local p; p="$(main_pid)"; [[ "$p" =~ ^[0-9]+$ && "$p" != "$OLD_MAIN" ]]; }
one_bot() { [[ "$(bot_pids | wc -l | tr -d ' ')" -eq 1 ]]; }
no_bot() { [[ -z "$(bot_pids)" ]]; }
helper() { (cd "$DIR" && /usr/bin/python3 bin/setup_helper.py "$@"); }
api_up() { ctl polls; }
start_api() {
  api_up && return 0
  nohup /usr/bin/python3 "$SRC/tests/e2e/service/fake_bot_api.py" serve --state "$WORK/api-state.json" \
    >"$WORK/api.log" 2>&1 &
  wait_until 20 api_up || die "fake Bot API did not start"
}
task() {
  ctl push "$OWNER" "$1"
  ctl wait "$OWNER" "echo: $1" 60 || die "no answer to '$1': $(ctl text "$OWNER" | tail -n 5)"
}
wait_new_bot() {
  local old="$1" deadline=$(( $(date +%s) + $2 )) pids
  while (( $(date +%s) < deadline )); do
    pids="$(bot_pids)"
    if [[ -n "$pids" && "$(wc -l <<<"$pids" | tr -d ' ')" -eq 1 && "$pids" != "$old" ]]; then
      echo "$pids"; return 0
    fi
    sleep 0.2
  done
  return 1
}

install() {   # a fresh or repeated install through `kickagents setup`, output in $WORK/install.log
  export TG_AGENT_API_BASE="$API" KICKAGENTS_NO_BRAND=1 KICKAGENTS_APP=0 KICKAGENTS_DIR="$DIR"
  export PATH="$FAKEBIN:$PATH"
  if [[ ! -f "$DIR/secrets.env" ]]; then
    printf '%s\n' "$TOKEN" | "$SRC/bin/kickagents" setup --no-start
    printf '%s' "$API" | helper set TG_AGENT_API_BASE
    printf '%s' "$LABEL" | helper set TG_AGENT_LAUNCHD_LABEL
    printf '%s' "$WORK/agent-calls.jsonl" | helper set FAKE_AGENT_LOG
    printf '%s' "$WORK/audit.log" | helper set TG_AGENT_LOG    # not a real install's chat state
    printf '%s' "0" | helper set TG_AGENT_MENU_BAR
    # never the owner's real Pro: no license file under ~/.kickagents, no license server
    printf '%s' "$WORK/license.key" | helper set KICKAGENTS_LICENSE_FILE
    printf '%s' "" | helper set KICKAGENTS_LICENSE_SERVER
    printf '%s' "1" | helper set KICKAGENTS_NO_NOTIFY        # crashguard: no osascript dialogs
  fi
  "$SRC/bin/kickagents" setup 2>&1 | tee "$WORK/install.log"
  ! grep -q "Bootstrap failed" "$WORK/install.log" || die "launchctl: Bootstrap failed"
}

phase_install_and_crash() {
  say "install under launchd ($LABEL)"
  start_api
  { echo '#!/usr/bin/python3'; cat "$SRC/tests/integration/fake_agent.py"; } > "$FAKEBIN/claude"
  chmod 755 "$FAKEBIN/claude"
  for f in .zshrc .zprofile .bash_profile .profile; do
    shasum "$HOME/$f" 2>/dev/null || echo "none $f"
  done > "$WORK/rc.before"
  install
  wait_until 20 loaded || die "the LaunchAgent is not loaded"
  wait_until 30 one_bot || die "expected one bot: $(bot_pids | tr '\n' ' ')"
  launchctl print "$DOMAIN/$LABEL" | grep -E "state =|pid =|last exit" | sed 's/^/    /'
  # pair and a first task, so the session can be checked after the login
  local code; code="$(helper get TG_AGENT_SETUP_CODE)"
  ctl push "$OWNER" "/start $code"
  ctl wait "$OWNER" "Paired" 30 || die "pairing failed"
  ctl click "$OWNER" "wz:agent:claude"; ctl wait "$OWNER" "2/4" 30
  mkdir -p "$HOME/kickagents-e2e-proj"; ctl push "$OWNER" "$HOME/kickagents-e2e-proj"
  ctl button "$OWNER" "☑️ kickagents-e2e-proj " || die "project not selected"
  ctl click "$OWNER" "wz:done"; ctl wait "$OWNER" "3/4" 30
  ctl click "$OWNER" "wz:perm:ask"; ctl wait "$OWNER" "4/4" 30
  ctl click "$OWNER" "wz:nav:off"; ctl wait "$OWNER" "Setup done" 30 || die "wizard"
  task "mac-first-task"
  ok "installed, paired, answered"

  say "kill -9 of the bot: back after ThrottleInterval (CORE-E2E-29)"
  local pid new t0 t1 main
  pid="$(bot_pids)"; t0=$(date +%s)
  kill -9 "$pid"
  new="$(wait_new_bot "$pid" 40)" || die "no new bot after kill -9"
  t1=$(date +%s)
  ok "bot $pid -> $new after $((t1 - t0)) s (ThrottleInterval 10 s)"
  say "kill -9 of start.sh (the job's main process): still one bot"
  main="$(main_pid)"
  [[ -n "$main" ]] || die "no main pid in launchctl print"
  kill -9 "$main"
  OLD_MAIN="$main"
  wait_until 40 new_main \
    || die "launchd did not start the job again"
  wait_until 30 one_bot || die "two bots after the main process was killed: $(bot_pids | tr '\n' ' ')"
  ok "main $main killed -> job back, one bot ($(bot_pids))"
  say "install again over the running one: no 'Bootstrap failed: 5', one job, one bot"
  install
  wait_until 20 loaded || die "not loaded after the re-install"
  [[ "$(launchctl list | awk -v l="$LABEL" '$3 == l' | wc -l | tr -d ' ')" -eq 1 ]] \
    || die "more than one job"
  wait_until 30 one_bot || die "expected one bot after the re-install: $(bot_pids | tr '\n' ' ')"
  task "mac-after-reinstall"
  ok "re-install restarted it cleanly"
  echo
  echo "Next: log out and in again (or reboot), then run: $0 after-login"
}

set_secret() { printf '%s' "$2" | helper set "$1"; }
job_running() { [[ "$(launchctl print "$DOMAIN/$LABEL" 2>/dev/null)" == *"state = running"* ]]; }
job_idle() { loaded && ! job_running && no_bot; }
stays_idle() { if wait_until "$1" job_running; then return 1; fi; no_bot; }
status_says() { local out; out="$( (cd "$DIR" && ./start.sh status) 2>&1)" || true; [[ "$out" == *"$1"* ]]; }

phase_guard() {
  say "when restarting cannot help (crashguard under launchd)"
  start_api
  # start.sh restart/daemon write the plist with this shell's PATH: the fake claude first,
  # as install() does (never the real CLI)
  export PATH="$FAKEBIN:$PATH" KICKAGENTS_APP=0
  set_secret KICKAGENTS_CRASH_BASE_SEC 1
  set_secret KICKAGENTS_CRASH_MAX_SEC 2
  set_secret KICKAGENTS_CRASH_GIVE_UP 3
  [[ -f "$HOME/Library/LaunchAgents/$LABEL.config.plist" ]] || die "no secrets.env watcher agent"
  # 1. a wrong setting: exit 0 to launchd (no restart), the owner told, a fix starts it
  set_secret TG_AGENT_DEFAULT_AGENT bogus
  (cd "$DIR" && ./start.sh restart) >/dev/null
  wait_until 30 job_idle || die "a wrong setting left the bot running"
  stays_idle 15 || die "a wrong setting was restarted"
  status_says "a setting in secrets.env is wrong" || die "status does not say why"
  ctl wait "$OWNER" "kickagents stopped: a setting in secrets.env is wrong" 30 \
    || die "the owner was not told in Telegram"
  ok "exit 78: stays stopped, status and Telegram say what to fix"
  set_secret TG_AGENT_DEFAULT_AGENT ""
  wait_until 40 one_bot || die "fixing secrets.env did not start it (the watcher agent)"
  task "mac-after-config-fix"
  ok "fixed secrets.env: started again by itself"
  # 2. a crash loop gives up after 3 crashes and stays stopped
  local pid n
  for n in 1 2 3; do
    wait_until 60 one_bot || die "no bot to crash ($n)"
    pid="$(bot_pids)"
    kill -9 "$pid"
    wait_until 20 bash -c "! kill -0 $pid 2>/dev/null" || die "bot $pid did not die"
  done
  wait_until 60 job_idle || die "it kept restarting after 3 crashes"
  stays_idle 20 || die "launchd undid 'gave up'"
  status_says "crashed 3 times in a row" || die "status does not say it gave up"
  ctl wait "$OWNER" "crashed 3 times in a row" 30 || die "the owner was not told it gave up"
  ok "3 crashes in a row: gave up, stays stopped, the owner is told once"
  # 3. the owner starts it: a fresh count
  (cd "$DIR" && ./start.sh daemon) >/dev/null
  wait_until 30 one_bot || die "./start.sh daemon did not start it after it gave up"
  task "mac-after-gave-up"
  # 4. KEEPALIVE=1 (launchd restarts even exit 0): a stop unloads the job instead of a
  #    respawn every 10 s; fixing secrets.env loads it again (the watcher)
  set_secret TG_AGENT_LAUNCHD_KEEPALIVE 1
  (cd "$DIR" && ./start.sh restart) >/dev/null
  wait_until 30 one_bot || die "no bot with KEEPALIVE=1"
  set_secret TG_AGENT_DEFAULT_AGENT bogus
  (cd "$DIR" && ./start.sh restart) >/dev/null
  wait_until 40 not_loaded || die "KEEPALIVE=1: the stopped job stays loaded (respawns every 10 s)"
  if wait_until 15 loaded; then die "KEEPALIVE=1: the job came back by itself"; fi
  no_bot || die "a bot runs: $(bot_pids)"
  ok "KEEPALIVE=1: a wrong setting unloads the job, no respawn"
  set_secret TG_AGENT_DEFAULT_AGENT ""
  wait_until 40 one_bot || die "KEEPALIVE=1: fixing secrets.env did not load it again"
  task "mac-keepalive-after-fix"
  set_secret TG_AGENT_LAUNCHD_KEEPALIVE ""
  (cd "$DIR" && ./start.sh restart) >/dev/null
  wait_until 30 one_bot || die "no bot after going back to the default KeepAlive"
  ok "KEEPALIVE=1: fixed secrets.env loads it again"
  set_secret KICKAGENTS_CRASH_BASE_SEC ""
  set_secret KICKAGENTS_CRASH_MAX_SEC ""
  set_secret KICKAGENTS_CRASH_GIVE_UP ""
  ok "./start.sh daemon: running again"
}

phase_after_login() {
  say "after logout/login or a reboot"
  start_api
  wait_until 60 loaded || die "the LaunchAgent is not loaded after the login"
  wait_until 60 one_bot || die "no single bot after the login: $(bot_pids | tr '\n' ' ')"
  task "mac-after-login"
  ok "running again after the login"
}

phase_uninstall() {
  say "uninstall: ./start.sh stop (bin/uninstall-macos-launchagent.sh) (CORE-E2E-32)"
  (cd "$DIR" && ./start.sh stop)
  wait_until 20 not_loaded || die "still loaded"
  wait_until 20 no_bot || die "a bot is left: $(bot_pids)"
  [[ ! -f "$HOME/Library/LaunchAgents/$LABEL.plist" ]] || die "the plist is still there"
  [[ ! -f "$HOME/Library/LaunchAgents/$LABEL.config.plist" ]] || die "the watcher plist is still there"
  for f in .zshrc .zprofile .bash_profile .profile; do
    shasum "$HOME/$f" 2>/dev/null || echo "none $f"
  done > "$WORK/rc.after"
  cmp -s "$WORK/rc.before" "$WORK/rc.after" || die "shell startup files changed (PATH lines?)"
  [[ -f "$DIR/secrets.env" ]] || die "secrets.env is gone (the docs say the folder stays)"
  ok "no job, no plist, no bot, no PATH lines; the folder and settings stay (as documented)"
  echo "Remove the test install: rm -rf \"$DIR\" \"$WORK\" \"$HOME/kickagents-e2e-proj\"; pkill -f fake_bot_api.py"
}

case "${1:-}" in
  install-and-crash) phase_install_and_crash ;;
  guard) phase_guard ;;
  after-login) phase_after_login ;;
  uninstall) phase_uninstall ;;
  *) echo "usage: KICKAGENTS_SERVICE_VM=1 $0 install-and-crash|after-login|uninstall" >&2; exit 2 ;;
esac
