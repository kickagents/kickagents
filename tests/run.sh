#!/usr/bin/env bash
# The strict way to run the suite (what CI and the pre-push hook should use):
# dev mode, leaked files/sockets/pipes fail the run instead of passing silently.
set -euo pipefail
cd "$(dirname "$0")/.."
# PYTHON: another interpreter, e.g. macOS's own /usr/bin/python3 (CORE-E2E-35)
python3() { command "${PYTHON:-python3}" "$@"; }
python3 -X dev -W error::ResourceWarning -m unittest discover -s tests "$@"
