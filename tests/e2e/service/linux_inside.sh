#!/usr/bin/env bash
# The service-manager tier on Linux, run INSIDE a disposable machine with systemd as PID 1
# (the container from tests/e2e/service/run_linux.sh, or a VM such as kick-linux). Never
# run it on your own computer: it creates a user, enables linger and installs services.
#
#   linux_inside.sh PHASE        (as root; the code is in /opt/src, release N-1 in /opt/old)
#
# Phases, in order (run_linux.sh restarts the machine between crash/after-reboot and
# uninstall/after-uninstall):
#   setup            user with a space and a non-ASCII letter in HOME, linger, fake Bot API,
#                    fake claude CLI                                      (CORE-E2E-33)
#   install-old      release N-1 through `kickagents setup` with a relative KICKAGENTS_DIR
#   pair             pair the owner, run the setup wizard and a first task (CORE-E2E-31)
#   upgrade          install N over it: settings, pairing, session kept, one service
#   crash            kill -9 -> new PID after RestartSec; clean stop stays stopped
#                                                                         (CORE-E2E-28)
#   guard            crashguard: a wrong setting and a rejected token stay stopped until
#                    secrets.env changes; a crash loop gives up; start runs it again
#   after-reboot     linger: the bot runs again after a reboot, same session
#   uninstall        the documented way to stop for good                  (CORE-E2E-32)
#   after-uninstall  after a reboot: still off, the owner's data still there
set -euo pipefail
[[ -f /.dockerenv || "${KICKAGENTS_SERVICE_VM:-}" == 1 ]] || {
  echo "refusing to run outside a disposable container or VM (set KICKAGENTS_SERVICE_VM=1 in a VM)" >&2
  exit 2
}
[[ "$(id -u)" -eq 0 ]] || { echo "run as root" >&2; exit 2; }

SRC=/opt/src
OLD=/opt/old
KUSER=kick
KHOME="/home/Kick Üser"
OWNER=4242
API="http://127.0.0.1:18081"
TOKEN="4242:SERVICE-TIER-FAKE-TOKEN"
STATE=/var/lib/kick-e2e                  # what one phase hands to the next
mkdir -p "$STATE"

say() { printf '\n== %s\n' "$*"; }
ok() { printf '  ok: %s\n' "$*"; }
die() { printf '  FAIL: %s\n' "$*" >&2; exit 1; }
ctl() { python3 "$SRC/tests/e2e/service/fake_bot_api.py" ctl "$@"; }

# wait_until SECONDS CMD...: poll CMD every 0.2 s until it succeeds or the time is up
wait_until() {
  local deadline=$(( $(date +%s) + $1 )); shift
  until "$@" >/dev/null 2>&1; do
    (( $(date +%s) < deadline )) || return 1
    sleep 0.2
  done
}

kuid() { id -u "$KUSER"; }
# as_user 'shell code': run as the test user with a session bus, from its HOME
as_user() {
  local uid; uid="$(kuid)"
  runuser -u "$KUSER" -- env -i HOME="$KHOME" USER="$KUSER" LOGNAME="$KUSER" \
    LANG=C.UTF-8 XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    PATH="$KHOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
    TG_AGENT_API_BASE="$API" KICKAGENTS_NO_BRAND=1 KICKAGENTS_APP=0 \
    bash -c "cd \"\$HOME\" && $1"
}
unit() { as_user "systemctl --user $*"; }
bot_pids() { pgrep -u "$KUSER" -f 'bin/bot\.py' || true; }
one_bot() { [[ "$(bot_pids | wc -l)" -eq 1 ]]; }
no_bot() { [[ -z "$(bot_pids)" ]]; }
active() { unit is-active --quiet kickagents.service; }
inactive() { ! active; }
prop() { unit show -p "$1" --value kickagents.service; }
helper() { as_user "cd kickagents && python3 bin/setup_helper.py $*"; }
polls() { ctl polls; }
polled_since() { [[ "$(polls)" -gt "$1" ]]; }
last_session() {
  python3 - "$KHOME/agent-calls.jsonl" "$1" <<'PY'
import json, sys
calls = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
hits = [c for c in calls if sys.argv[2] in (c.get("prompt") or "")]
c = hits[-1]
print(c.get("session") or f"claude-sess-{c['pid']}")
PY
}
task() {   # task PROMPT: the owner sends it; the fake agent echoes it back
  ctl push "$OWNER" "$1"
  ctl wait "$OWNER" "echo: $1" 60 || die "no answer to '$1': $(ctl text "$OWNER" | tail -n 5)"
}

phase_setup() {
  say "setup: user '$KHOME', linger, fake Bot API, fake claude"
  id "$KUSER" >/dev/null 2>&1 || useradd -m -d "$KHOME" -s /bin/bash "$KUSER"
  cat > /etc/systemd/system/fake-bot-api.service <<UNIT
[Unit]
Description=fake Telegram Bot API for the kickagents service tier
[Service]
ExecStart=/usr/bin/python3 $SRC/tests/e2e/service/fake_bot_api.py serve --state /var/lib/fake-bot-api/state.json
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now fake-bot-api.service
  wait_until 20 polls || die "fake Bot API did not start"
  loginctl enable-linger "$KUSER"
  wait_until 30 test -S "/run/user/$(kuid)/bus" || die "no user manager (linger)"
  ok "user manager running for $KUSER"
  install -d -o "$KUSER" -g "$KUSER" "$KHOME/.local/bin" "$KHOME/proj"
  { echo '#!/usr/bin/python3'; cat "$SRC/tests/integration/fake_agent.py"; } > "$KHOME/.local/bin/claude"
  chown "$KUSER:$KUSER" "$KHOME/.local/bin/claude"
  chmod 755 "$KHOME/.local/bin/claude"
  cp "$KHOME/.bashrc" "$STATE/bashrc.before" 2>/dev/null || : > "$STATE/bashrc.before"
  cp "$KHOME/.profile" "$STATE/profile.before" 2>/dev/null || : > "$STATE/profile.before"
  ok "fake claude in ~/.local/bin"
}

# the installer asks for the token on stdin; --no-start first, so the test settings (the
# fake Bot API, the agent call log) are in secrets.env before the service starts
setup_with() {   # setup_with KICKAGENTS_BIN
  as_user "printf '%s\n' '$TOKEN' | KICKAGENTS_DIR=kickagents '$1' setup --no-start"
  as_user "cd kickagents && printf '%s' '$API' | python3 bin/setup_helper.py set TG_AGENT_API_BASE"
  as_user "cd kickagents && printf '%s' \"\$HOME/agent-calls.jsonl\" | python3 bin/setup_helper.py set FAKE_AGENT_LOG"
  as_user "cd kickagents && printf '%s' '0.5' | python3 bin/setup_helper.py set TG_AGENT_STREAM_FLUSH_SEC"
  as_user "KICKAGENTS_DIR=kickagents '$1' setup"
}

phase_install_old() {
  say "install release N-1 ($(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$OLD/agentbot/__init__.py")) with KICKAGENTS_DIR=kickagents (relative)"
  local before; before="$(polls)"
  setup_with "$OLD/bin/kickagents"
  [[ -f "$KHOME/kickagents/install.sh" ]] || die "not installed into \$HOME/kickagents"
  wait_until 20 active || die "service not active after install"
  wait_until 30 polled_since "$before" || die "the bot never polled the fake Bot API"
  wait_until 20 one_bot || die "expected one bot process: $(bot_pids | tr '\n' ' ')"
  ok "N-1 runs under systemd from '$KHOME/kickagents'"
}

phase_pair() {
  say "pair the owner, setup wizard, first task"
  local code; code="$(helper get TG_AGENT_SETUP_CODE)"
  [[ -n "$code" ]] || die "no pairing code in secrets.env"
  ctl push "$OWNER" "/start $code"
  ctl wait "$OWNER" "Paired" 30 || die "pairing failed: $(ctl text "$OWNER")"
  ctl wait "$OWNER" "1/4" 30 || die "no setup wizard"
  ctl click "$OWNER" "wz:agent:claude"
  ctl wait "$OWNER" "2/4" 30 || die "wizard step 2"
  ctl push "$OWNER" "$KHOME/proj"
  ctl button "$OWNER" "☑️ proj " || die "project not selected: $(ctl text "$OWNER" | tail -n 5)"
  ctl click "$OWNER" "wz:done"
  ctl wait "$OWNER" "3/4" 30 || die "wizard step 3"
  ctl click "$OWNER" "wz:perm:ask"
  ctl wait "$OWNER" "4/4" 30 || die "wizard step 4"
  ctl click "$OWNER" "wz:nav:off"
  ctl wait "$OWNER" "Setup done" 30 || die "wizard did not finish"
  task "svc-first-task"
  last_session svc-first-task > "$STATE/session"
  [[ "$(helper get TG_ALLOWED_USER_IDS)" == "$OWNER" ]] || die "owner not saved"
  ok "paired, session $(cat "$STATE/session")"
}

phase_upgrade() {
  say "install N over N-1"
  local token_before owner_before
  token_before="$(helper get TG_BOT_TOKEN)"
  owner_before="$(helper get TG_ALLOWED_USER_IDS)"
  as_user "KICKAGENTS_DIR=kickagents '$SRC/bin/kickagents' setup"
  cmp -s "$SRC/agentbot/app.py" "$KHOME/kickagents/agentbot/app.py" || die "the code was not updated"
  [[ "$(helper get TG_BOT_TOKEN)" == "$token_before" ]] || die "token changed"
  [[ "$(helper get TG_ALLOWED_USER_IDS)" == "$owner_before" ]] || die "pairing lost"
  [[ -z "$(helper get TG_AGENT_SETUP_CODE)" ]] || die "a pairing code came back"
  # the service and its secrets.env watcher (path + oneshot), nothing else
  units="$(cd "$KHOME/.config/systemd/user" && printf '%s ' kickagents*)"
  [[ "$units" == "kickagents-config.path kickagents-config.service kickagents.service " ]] \
    || die "unexpected unit files: $units"
  wait_until 20 active || die "service not active after the upgrade"
  wait_until 30 one_bot || die "expected one bot process after the upgrade: $(bot_pids | tr '\n' ' ')"
  task "svc-after-upgrade"
  [[ "$(last_session svc-after-upgrade)" == "$(cat "$STATE/session")" ]] || die "the session was lost in the upgrade"
  ok "settings, pairing and session kept; one service, one bot"
}

wait_new_bot() {   # wait_new_bot OLD_PID SECONDS: a different single bot process
  local old="$1" deadline=$(( $(date +%s) + $2 )) pids
  while (( $(date +%s) < deadline )); do
    pids="$(bot_pids)"
    if [[ -n "$pids" && "$(wc -l <<<"$pids")" -eq 1 && "$pids" != "$old" ]]; then
      echo "$pids"
      return 0
    fi
    sleep 0.2
  done
  return 1
}

phase_crash() {
  say "crashes under systemd (CORE-E2E-28)"
  local pid new t0 t1 restarts main
  wait_until 20 one_bot || die "no single bot to start with"
  restart_sec="$(prop RestartUSec)"
  ok "RestartUSec=$restart_sec StartLimitBurst=$(prop StartLimitBurst) StartLimitIntervalUSec=$(prop StartLimitIntervalUSec)"
  # 1. the bot is killed (OOM killer, kill -9): a new one after RestartSec
  pid="$(bot_pids)"; restarts="$(prop NRestarts)"; t0=$(date +%s)
  kill -9 "$pid"
  new="$(wait_new_bot "$pid" 40)" || die "no new bot after kill -9"
  t1=$(date +%s)
  (( t1 - t0 >= 8 )) || die "restarted after $((t1 - t0)) s, before RestartSec"
  [[ "$(prop NRestarts)" -gt "$restarts" ]] || die "NRestarts did not grow"
  ok "kill -9 bot $pid -> new bot $new after $((t1 - t0)) s"
  # 2. the service's main process is killed (the bot itself since `start.sh service`; it
  #    was start.sh, and the orphaned bot kept running next to a new one): one bot after
  main="$(prop MainPID)"; pid="$new"
  kill -9 "$main"
  sleep_until=$(( $(date +%s) + 25 ))
  while (( $(date +%s) < sleep_until )); do
    if active && [[ "$(prop MainPID)" != "$main" && "$(prop MainPID)" != 0 ]]; then break; fi
    sleep 0.2
  done
  active || die "service not active again after its main process was killed"
  wait_until 30 one_bot || die "two bots after the main process was killed: $(bot_pids | tr '\n' ' ')"
  ok "kill -9 main process $main -> service back, one bot ($(bot_pids))"
  # 3. the unit leaves the codes crashguard handles alone and reports every exit to it
  [[ "$(prop RestartPreventExitStatus)" == "76 77 78" ]] || die "RestartPreventExitStatus=$(prop RestartPreventExitStatus)"
  grep -q "after-exit" <<<"$(prop ExecStopPost)" || die "no ExecStopPost after-exit"
  ok "no restart on exit 76/77/78; every exit goes to crashguard"
  # 4. a clean stop of the bot (SIGTERM, as from the menu bar or kill): not restarted
  pid="$(bot_pids)"
  kill -TERM "$pid"
  wait_until 20 inactive || die "service still active after the bot stopped cleanly"
  if wait_until 13 active; then die "a clean stop was restarted"; fi
  no_bot || die "a bot process is left: $(bot_pids)"
  ok "SIGTERM: stopped, not restarted"
  as_user "cd kickagents && ./start.sh daemon"
  wait_until 20 one_bot || die "./start.sh daemon did not start it"
  # 5. ./start.sh stop: stays stopped
  as_user "cd kickagents && ./start.sh stop"
  wait_until 20 inactive || die "./start.sh stop left it active"
  if wait_until 13 active; then die "./start.sh stop was undone by a restart"; fi
  no_bot || die "a bot process is left after stop: $(bot_pids)"
  ok "./start.sh stop: stays stopped"
  as_user "cd kickagents && ./start.sh daemon"
  wait_until 20 one_bot || die "./start.sh daemon did not start it again"
  [[ "$(unit is-enabled kickagents.service)" == enabled ]] || die "not enabled for the next boot"
  ok "started again and enabled for the reboot"
}

set_secret() {   # set_secret NAME VALUE
  as_user "cd kickagents && printf '%s' '$2' | python3 bin/setup_helper.py set $1"
}
status_says() {   # status_says TEXT: ./start.sh status mentions it (read in full, no SIGPIPE)
  local out; out="$(as_user "cd kickagents && ./start.sh status" 2>&1 || true)"
  grep -qF "$1" <<<"$out"
}
settled() {   # stopped and no restart scheduled (auto-restart is a pending restart)
  [[ "$(prop ActiveState)" =~ ^(inactive|failed)$ && "$(prop SubState)" != auto-restart ]]
}
stays_inactive() {   # stays_inactive SECONDS: never active again in that time
  if wait_until "$1" active; then return 1; fi
  return 0
}

phase_guard() {
  say "when restarting cannot help (crashguard)"
  set_secret KICKAGENTS_CRASH_BASE_SEC 1
  set_secret KICKAGENTS_CRASH_MAX_SEC 2
  set_secret KICKAGENTS_CRASH_GIVE_UP 3
  as_user "cd kickagents && ./start.sh restart" >/dev/null
  wait_until 20 one_bot || die "no bot after the restart"
  # 1. a wrong setting: exit 78, no restart, the owner is told, fixing it starts it again
  set_secret TG_AGENT_DEFAULT_AGENT bogus
  as_user "cd kickagents && ./start.sh restart" >/dev/null
  wait_until 30 settled || die "a wrong setting left the service active"
  local restarts; restarts="$(prop NRestarts)"
  stays_inactive 15 || die "a wrong setting was restarted"
  [[ "$(prop NRestarts)" == "$restarts" ]] || die "NRestarts grew: $restarts -> $(prop NRestarts)"
  status_says "a setting in secrets.env is wrong" \
    || die "status does not say why"
  ctl wait "$OWNER" "kickagents stopped: a setting in secrets.env is wrong" 30 \
    || die "the owner was not told in Telegram"
  ok "exit 78: stays stopped, status and Telegram say what to fix"
  set_secret TG_AGENT_DEFAULT_AGENT ""
  wait_until 30 active || die "fixing secrets.env did not start it (kickagents-config.path)"
  wait_until 30 one_bot || die "no bot after the fix"
  task "svc-after-config-fix"
  ok "fixed secrets.env: started again by itself"
  # 2. a token Telegram rejects (401): exit 77, no restart, a new token starts it again
  set_secret TG_BOT_TOKEN "4242:A-REVOKED-TOKEN"
  as_user "cd kickagents && ./start.sh restart" >/dev/null
  wait_until 30 settled || die "a rejected token left the service active"
  stays_inactive 15 || die "a rejected token was restarted"
  status_says "Telegram rejected the bot token" \
    || die "status does not name the token"
  set_secret TG_BOT_TOKEN "$TOKEN"
  wait_until 30 active || die "a new token did not start it"
  wait_until 30 one_bot || die "no bot after the new token"
  task "svc-after-token-fix"
  ok "exit 77: stays stopped until the token changes"
  # 3. a crash loop: pauses, then it gives up after GIVE_UP crashes and stays stopped
  local pid n
  for n in 1 2 3; do
    wait_until 60 one_bot || die "no bot to crash ($n)"
    pid="$(bot_pids)"
    kill -9 "$pid"
    wait_until 20 bash -c "! kill -0 $pid 2>/dev/null" || die "bot $pid did not die"
  done
  wait_until 60 settled || die "it kept restarting after 3 crashes"
  stays_inactive 20 || die "a restart undid 'gave up'"
  status_says "crashed 3 times in a row" \
    || die "status does not say it gave up"
  ctl wait "$OWNER" "crashed 3 times in a row" 30 || die "the owner was not told it gave up"
  ok "3 crashes in a row: gave up, stays stopped, the owner is told once"
  # 4. the owner starts it: a fresh count
  as_user "cd kickagents && ./start.sh daemon" >/dev/null
  wait_until 30 one_bot || die "./start.sh daemon did not start it after it gave up"
  task "svc-after-gave-up"
  set_secret KICKAGENTS_CRASH_BASE_SEC ""
  set_secret KICKAGENTS_CRASH_MAX_SEC ""
  set_secret KICKAGENTS_CRASH_GIVE_UP ""
  ok "./start.sh daemon: running again"
}

phase_after_reboot() {
  say "after a reboot (linger)"
  wait_until 60 test -S "/run/user/$(kuid)/bus" || die "no user manager after the reboot"
  wait_until 60 active || die "the service did not start after the reboot"
  wait_until 30 one_bot || die "expected one bot after the reboot: $(bot_pids | tr '\n' ' ')"
  wait_until 30 polled_since 0 || die "the bot does not poll after the reboot"
  task "svc-after-reboot"
  [[ "$(last_session svc-after-reboot)" == "$(cat "$STATE/session")" ]] || die "the session was lost in the reboot"
  ok "running after the reboot, same session"
}

phase_uninstall() {
  say "uninstall (docs/QUICKSTART.md: systemctl --user disable --now kickagents kickagents-config.path)"
  unit disable --now kickagents.service kickagents-config.path
  wait_until 20 inactive || die "still active"
  wait_until 20 no_bot || die "a bot is left: $(bot_pids)"
  [[ "$(unit is-enabled kickagents.service 2>/dev/null || true)" != enabled ]] || die "still enabled"
  [[ "$(unit is-enabled kickagents-config.path 2>/dev/null || true)" != enabled ]] || die "the secrets.env watcher is still enabled"
  cmp -s "$KHOME/.bashrc" "$STATE/bashrc.before" || die ".bashrc was changed by the install"
  cmp -s "$KHOME/.profile" "$STATE/profile.before" || die ".profile was changed by the install"
  ok "stopped and disabled; no PATH lines were ever added"
}

phase_after_uninstall() {
  say "after a reboot: still off, data kept"
  wait_until 60 test -S "/run/user/$(kuid)/bus" || die "no user manager after the reboot"
  if wait_until 15 active; then die "the disabled service came back after the reboot"; fi
  no_bot || die "a bot runs after the reboot: $(bot_pids)"
  [[ -f "$KHOME/kickagents/secrets.env" && "$(helper get TG_ALLOWED_USER_IDS)" == "$OWNER" ]] \
    || die "the owner's settings are gone"
  ok "off after the reboot; secrets.env and the pairing are still there (as documented)"
}

case "${1:-}" in
  setup) phase_setup ;;
  install-old) phase_install_old ;;
  pair) phase_pair ;;
  upgrade) phase_upgrade ;;
  crash) phase_crash ;;
  guard) phase_guard ;;
  after-reboot) phase_after_reboot ;;
  uninstall) phase_uninstall ;;
  after-uninstall) phase_after_uninstall ;;
  *) echo "usage: $0 setup|install-old|pair|upgrade|crash|after-reboot|uninstall|after-uninstall" >&2; exit 2 ;;
esac
