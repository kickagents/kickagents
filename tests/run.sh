#!/usr/bin/env bash
# The strict way to run the suite (what CI and the pre-push hook should use):
# dev mode, leaked files/sockets/pipes fail the run instead of passing silently.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -X dev -W error::ResourceWarning -m unittest discover -s tests "$@"
