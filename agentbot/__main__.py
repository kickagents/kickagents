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


def _drop_start_dir(path=None, cwd=None):
    """`python3 -m agentbot` puts the start directory first on sys.path, so a stray
    `kickagents_pro.py` there would be imported as Pro. The package is already imported
    (its submodules load through the package itself), so drop that entry; the repo root
    stays when the bot was started from it."""
    path = sys.path if path is None else path
    cwd = os.path.realpath(os.getcwd() if cwd is None else cwd)
    root = os.path.realpath(config.ROOT)
    path[:] = [p for p in path
               if not ((p == "" or os.path.realpath(p) == cwd) and cwd != root)]


def run():
    _drop_start_dir()
    config.load_app_env()                     # pip install: ~/.kickagents/secrets.env
    _add_pro_path()
    from agentbot.app import main
    try:
        main()
    except KeyboardInterrupt:
        print("\n[ok] stopped.", flush=True)


if __name__ == "__main__":
    run()
