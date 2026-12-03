#!/usr/bin/env python3
"""Entry point. Real code lives in the `agentbot` package (see README)."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# Pro (optional): KICKAGENTS_PRO_PATH, or a `pro/` folder next to the core.
PRO = os.environ.get("KICKAGENTS_PRO_PATH") or os.path.join(ROOT, "pro")
if os.path.isdir(PRO):
    sys.path.insert(0, PRO)

from agentbot.app import main  # noqa: E402

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[ok] stopped.", flush=True)
