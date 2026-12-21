"""Test helper: show the bot's log lines the way the running bot does (agentbot.logs.setup),
so a test can read `[warn] ...` from a patched sys.stderr / sys.stdout."""

from __future__ import annotations

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import logs


def reset():
    log = logging.getLogger(logs.LOGGER)
    for h in list(log.handlers):
        if getattr(h, "_kickagents", False):
            log.removeHandler(h)
    log.setLevel(logging.NOTSET)
    log.propagate = True


def bot_logs(test):
    """Turn bot log output on for one test (undone at cleanup)."""
    logs.setup()
    test.addCleanup(reset)
