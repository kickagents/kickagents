#!/usr/bin/env bash
# Run every test tier of the core with one command and print a summary.
#
#   bash tests/e2e/run_all.sh              unit + integration + journeys (hermetic, ~2 min)
#   KICKAGENTS_E2E=1 bash tests/e2e/run_all.sh
#                                          + the real-Telegram tier (test environment, opt-in)
#   KICKAGENTS_LIVE=claude bash tests/e2e/run_all.sh
#                                          + one real "reply PONG" per named agent CLI (costs tokens)
#   KICKAGENTS_LIVE=claude KICKAGENTS_LIVE_K=3 bash tests/e2e/run_all.sh
#                                          + pass^3 per named agent (create a file, answer; cost cap)
#   KICKAGENTS_SERVICE=linux bash tests/e2e/run_all.sh
#                                          + the Linux service tier: systemd in a Docker container
#                                            (install N-1 and N, kill -9, reboot, uninstall)
#   KICKAGENTS_SYSTEM_PYTHON=1 bash tests/e2e/run_all.sh
#                                          + the whole suite again on macOS's /usr/bin/python3
#   KICKAGENTS_FIXTURES_CHECK=1 bash tests/e2e/run_all.sh
#                                          + re-record the CLI streams (cheapest models) and fail
#                                            on new or vanished event types (costs tokens)
#   KICKAGENTS_E2E_EXTRA="cmd1;cmd2" bash tests/e2e/run_all.sh
#                                          + suites that live outside this repo (each command is
#                                            run with bash -c from the repo root)
#
# The macOS (launchd) and Windows (Task Scheduler) service tiers run inside a VM only:
# tests/e2e/service/macos_inside.sh and windows_inside.ps1 (see tests/e2e/README.md).
#
# Options: --only NAME (core, journeys, real-telegram, service-linux, system-python,
# fixtures-check, extra-N; --only also runs an opt-in suite), --list.
# Logs: one file per suite in $KICKAGENTS_E2E_REPORTS (default: a new temp folder), printed at
# the end. Exit status: 0 only when every suite that ran passed; skipped suites do not fail.
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 2
ROOT="$PWD"
PY="${PYTHON:-python3}"
E2E_PY="${KICKAGENTS_E2E_PYTHON:-$ROOT/../.venv-e2e/bin/python}"
REPORTS="${KICKAGENTS_E2E_REPORTS:-$(mktemp -d "${TMPDIR:-/tmp}/kickagents-e2e.XXXXXX")}"
mkdir -p "$REPORTS"
ONLY=""
case "${1:-}" in
  --only) ONLY="${2:?--only needs a suite name}" ;;
  --list) echo "core journeys real-telegram service-linux system-python fixtures-check extra-N"; exit 0 ;;
  "") ;;
  *) echo "usage: $0 [--only NAME | --list]" >&2; exit 2 ;;
esac

declare -a NAMES RESULTS TIMES
FAILED=0

run() {   # run NAME COMMAND...: time it, keep its log, record the outcome
  local name="$1"; shift
  if [[ -n "$ONLY" && "$ONLY" != "$name" ]]; then return; fi
  local log="$REPORTS/$name.log" start end status
  echo "==> $name: $*"
  start=$(date +%s)
  "$@" >"$log" 2>&1
  status=$?
  end=$(date +%s)
  tail -n 4 "$log" | sed 's/^/    /'
  NAMES+=("$name"); TIMES+=("$((end - start))s")
  if [[ $status -eq 0 ]]; then RESULTS+=("pass"); else RESULTS+=("FAIL ($status)"); FAILED=1; fi
}

skip() {
  if [[ -n "$ONLY" && "$ONLY" != "$1" ]]; then return; fi
  NAMES+=("$1"); RESULTS+=("skipped: $2"); TIMES+=("-")
}

# 1. unit + integration (+ journeys, they are part of discover): strict mode, as in CI
run core bash tests/run.sh
# 2. the journeys alone, so a failure there is visible at a glance (fast, ~10 s)
if [[ -z "$ONLY" || "$ONLY" == journeys ]]; then
  run journeys "$PY" -X dev -W error::ResourceWarning -m unittest -v tests.integration.test_it_journeys
fi
# 3. real Telegram (test environment): needs the one-time setup in tests/e2e/README.md
if [[ "${KICKAGENTS_E2E:-}" == 1 ]]; then
  if [[ -x "$E2E_PY" && -f "$HOME/.kickagents-e2e/config.json" ]]; then
    run real-telegram "$E2E_PY" -m unittest -v tests.e2e.test_real_telegram
  else
    skip real-telegram "no $E2E_PY or ~/.kickagents-e2e/config.json (see tests/e2e/README.md)"
  fi
else
  skip real-telegram "opt-in: KICKAGENTS_E2E=1"
fi
# 4. the Linux service tier: the real systemd in a disposable container (needs Docker)
if [[ "${KICKAGENTS_SERVICE:-}" == linux || "$ONLY" == service-linux ]]; then
  if docker ps >/dev/null 2>&1; then
    run service-linux bash tests/e2e/service/run_linux.sh
  else
    skip service-linux "Docker is not running"
  fi
else
  skip service-linux "opt-in: KICKAGENTS_SERVICE=linux (Docker)"
fi
# 5. the suite on the Python that macOS ships (3.9)
if [[ "${KICKAGENTS_SYSTEM_PYTHON:-}" == 1 || "$ONLY" == system-python ]]; then
  run system-python bash tests/e2e/system_python.sh
else
  skip system-python "opt-in: KICKAGENTS_SYSTEM_PYTHON=1"
fi
# 6. CLI stream drift: re-record with the cheapest models, compare the event types
if [[ "${KICKAGENTS_FIXTURES_CHECK:-}" == 1 || "$ONLY" == fixtures-check ]]; then
  run fixtures-check "$PY" tests/fixtures/record.py --check
else
  skip fixtures-check "opt-in: KICKAGENTS_FIXTURES_CHECK=1 (costs tokens)"
fi
# 7. suites from other repositories (closed add-ons, servers), one command each
if [[ -n "${KICKAGENTS_E2E_EXTRA:-}" ]]; then
  IFS=';' read -r -a EXTRA <<<"$KICKAGENTS_E2E_EXTRA"
  for i in "${!EXTRA[@]}"; do
    run "extra-$((i + 1))" bash -c "${EXTRA[$i]}"
  done
fi

echo
echo "Summary (logs in $REPORTS):"
for i in "${!NAMES[@]}"; do
  printf '  %-15s %-8s %s\n' "${NAMES[$i]}" "${TIMES[$i]}" "${RESULTS[$i]}"
done
[[ -n "${KICKAGENTS_LIVE:-}" ]] && echo "  (live CLI tier ran inside core: KICKAGENTS_LIVE=$KICKAGENTS_LIVE)"
exit "$FAILED"
