"""Run the bot: `python3 -m agentbot` from the repo root, `bin/bot.py`, or the
`kickagents-bot` command of a `pip install`."""

import os
import sys

from agentbot import config


def _add_pro_path():
    """Pro (optional): KICKAGENTS_PRO_PATH, or `pro/` in the app folder (config.app_dir)."""
    pro = config.pro_path()
    if os.path.isdir(pro) and pro not in sys.path:
        sys.path.append(pro)                  # after the stdlib: Pro can never shadow it


def run():
    config.load_app_env()                     # pip install: ~/.kickagents/secrets.env
    _add_pro_path()
    from agentbot.app import main
    try:
        main()
    except KeyboardInterrupt:
        print("\n[ok] stopped.", flush=True)


if __name__ == "__main__":
    run()
