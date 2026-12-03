"""Run the bot: `python3 -m agentbot` from the repo root, or `bin/bot.py`."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Pro (optional): KICKAGENTS_PRO_PATH, or a `pro/` folder next to the core.
PRO = os.environ.get("KICKAGENTS_PRO_PATH") or os.path.join(ROOT, "pro")
if os.path.isdir(PRO):
    sys.path.append(PRO)                      # after the stdlib: Pro can never shadow it

from agentbot.app import main  # noqa: E402


def run():
    try:
        main()
    except KeyboardInterrupt:
        print("\n[ok] stopped.", flush=True)


if __name__ == "__main__":
    run()
