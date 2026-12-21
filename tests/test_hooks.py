import io
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from logcapture import bot_logs

from agentbot import hooks


class FakeApp:
    def __init__(self):
        self.hooks = hooks.Hooks()


def fake_pro(activate):
    return lambda: types.SimpleNamespace(activate=activate)


class AllowsTests(unittest.TestCase):
    def test_free_edition_applies_free_limits(self):
        h = hooks.Hooks()
        self.assertTrue(h.allows("projects", 2))
        self.assertFalse(h.allows("projects", 3))
        self.assertTrue(h.allows("agents", 1))
        self.assertFalse(h.allows("agents", 2))
        self.assertFalse(h.allows("unknown-feature", 1))

    def test_pro_answer_wins(self):
        h = hooks.Hooks()
        h.allows_fn = lambda feature, n: True
        self.assertTrue(h.allows("projects", 50))

    def test_broken_pro_falls_back_to_free_limits(self):
        h = hooks.Hooks()

        def boom(feature, n):
            raise RuntimeError("bug")
        h.allows_fn = boom
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertTrue(h.allows("projects", 2))
            self.assertFalse(h.allows("projects", 3))


class LoadProTests(unittest.TestCase):
    def test_no_pro_package_means_free_edition(self):
        app = FakeApp()

        def missing():
            raise ImportError("no kickagents_pro")
        self.assertIsNone(hooks.load_pro(app, importer=missing))
        self.assertEqual(app.hooks.edition, "free")

    def test_pro_registers_when_it_accepts(self):
        app = FakeApp()

        def activate(a, h):
            h.runner_cls = object
            return True
        self.assertIsNotNone(hooks.load_pro(app, importer=fake_pro(activate)))
        self.assertEqual(app.hooks.edition, "pro")
        self.assertIs(app.hooks.runner_cls, object)

    def test_pro_declining_leaves_nothing_registered(self):
        app = FakeApp()

        def activate(a, h):
            h.runner_cls = object                 # half-registered, then declines
            return False
        self.assertIsNone(hooks.load_pro(app, importer=fake_pro(activate)))
        self.assertEqual(app.hooks.edition, "free")
        self.assertIsNone(app.hooks.runner_cls)

    def test_pro_crash_never_breaks_startup(self):
        app = FakeApp()

        def activate(a, h):
            h.allows_fn = lambda f, n: True
            raise RuntimeError("bad key file")
        bot_logs(self)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(hooks.load_pro(app, importer=fake_pro(activate)))
        self.assertIn("[warn] Pro failed to activate, running the free edition: bad key file",
                      err.getvalue())
        self.assertIn("Traceback", err.getvalue())
        self.assertIsNone(app.hooks.allows_fn)


if __name__ == "__main__":
    unittest.main()
