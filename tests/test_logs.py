"""Diagnostics go through `logging` and look like the old print lines (agentbot/logs.py)."""

from __future__ import annotations

import io
import logging
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import logs

TOKEN = "123456789:AAH" + "x" * 32          # the shape of a Telegram bot token


class LogsTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self._reset)

    def _reset(self):
        log = logging.getLogger("agentbot")
        for h in list(log.handlers):
            if getattr(h, "_kickagents", False):
                log.removeHandler(h)
        log.setLevel(logging.NOTSET)
        log.propagate = True

    def run_logged(self, fn):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            logs.setup()
            logs.setup()                               # twice: still one line per record
            fn(logging.getLogger("agentbot.some.module"))
        return out.getvalue(), err.getvalue()

    def test_info_to_stdout_warnings_and_errors_to_stderr_in_the_old_format(self):
        out, err = self.run_logged(lambda log: (log.info("bot %s", "up"),
                                                log.warning("getUpdates: %s", "timeout"),
                                                log.error("other copy")))
        self.assertEqual(out, "[info] bot up\n")
        self.assertEqual(err, "[warn] getUpdates: timeout\n[error] other copy\n")

    def test_exception_keeps_the_traceback(self):
        def fail(log):
            try:
                raise RuntimeError("handler bug")
            except RuntimeError:
                log.exception("update 5 failed")
        _out, err = self.run_logged(fail)
        self.assertTrue(err.startswith("[error] update 5 failed\nTraceback"), err)
        self.assertIn("RuntimeError: handler bug", err)

    def test_secrets_are_masked(self):
        _out, err = self.run_logged(lambda log: log.warning("call failed: %s",
                                                            f"https://x/bot{TOKEN}/getMe"))
        self.assertNotIn(TOKEN, err)

    def test_without_setup_the_package_prints_nothing(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            logging.getLogger("agentbot.agent").warning("footer: boom")
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
