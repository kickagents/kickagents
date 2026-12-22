#!/usr/bin/env bash
# Run every test tier of the core with one command and print a summary.
#
#   bash tests/e2e/run_all.sh              unit + integration + journeys (hermetic, ~2 min)
#   KICKAGENTS_E2E=1 bash tests/e2e/run_all.sh
#                                          + the real-Telegram tier (test environment, opt-in)
#   KICKAGENTS_LIVE=claude bash tests/e2e/run_all.sh
#                                          + one real "reply PONG" per named agent CLI (costs tokens)
#   KICKAGENTS_E2E_EXTRA="cmd1;cmd2" bash tests/e2e/run_all.sh
#                                          + suites that live outside this repo (each command is
#                                            run with bash -c from the repo root)
#
# Options: --only NAME (core, journeys, real-telegram, extra-N), --list.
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
  --list) echo "core journeys real-telegram extra-N"; exit 0 ;;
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
# 4. suites from other repositories (closed add-ons, servers), one command each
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
