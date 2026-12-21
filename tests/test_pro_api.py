"""The Pro contract: every core name Pro relies on must keep existing (see agentbot/pro_api.py)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import app, pro_api, telegram


class ProApiTests(unittest.TestCase):
    def test_exported_names_exist_and_are_callable_or_modules(self):
        for name in ("Runner", "reap", "Backend", "ClaudeBackend", "CodexBackend", "CursorBackend",
                     "Sink", "codex_model_info", "split_model_effort", "project_by_name", "enter_dir",
                     "is_allowed_path", "project_for_path", "project_root", "http_get"):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(pro_api, name)))

    def test_all_lists_every_exported_name(self):
        """`__all__` is the contract linters and type checkers read: a name dropped from the
        imports (an unused-import fix) must fail here, not in a Pro build."""
        for name in pro_api.__all__:
            with self.subTest(name=name):
                self.assertTrue(hasattr(pro_api, name), name)
        self.assertIn("reap", pro_api.__all__)

    def test_app_methods_pro_calls_exist(self):
        for name in pro_api.APP_METHODS:
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(app.App, name, None)), name)

    def test_app_attributes_are_set_by_init(self):
        with open(app.__file__, encoding="utf-8") as f:
            src = f.read()
        for name in pro_api.APP_ATTRIBUTES:
            with self.subTest(name=name):
                self.assertIn(f"self.{name} = ", src)

    def test_telegram_methods_exist(self):
        for name in pro_api.TELEGRAM_METHODS:
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(telegram.Telegram, name, None)), name)


if __name__ == "__main__":
    unittest.main()
