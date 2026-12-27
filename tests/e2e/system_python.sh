#!/usr/bin/env bash
# The whole strict suite on the Python that macOS itself ships (CORE-E2E-35):
# /usr/bin/python3 from the Command Line Tools, 3.9 today, the oldest Python the bot
# supports. CI's setup-python never runs it. Installs nothing; safe on any Mac.
#
#   bash tests/e2e/system_python.sh            /usr/bin/python3
#   SYSTEM_PYTHON=/path/python3 bash tests/e2e/system_python.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
py="${SYSTEM_PYTHON:-/usr/bin/python3}"
if [[ ! -x "$py" ]] || ! "$py" -c 'import sys' >/dev/null 2>&1; then
  echo "skipped: no working $py (on macOS: xcode-select --install)"
  exit 0
fi
version="$("$py" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
echo "system Python: $py $version"
"$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || { echo "Python 3.9+ is required, found $version" >&2; exit 1; }
PYTHON="$py" exec bash tests/run.sh
