"""bin/supervise.py: keeps the bot running where there is no launchd/systemd (Windows)."""

import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("supervise", os.path.join(ROOT, "bin", "supervise.py"))
supervise = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervise)


class RestartRuleTests(unittest.TestCase):
    def test_clean_exit_stops_update_restarts_now_crash_waits(self):
        self.assertEqual(supervise.next_pause(0, 5, 0), (True, 0))           # Quit / stop
        self.assertEqual(supervise.next_pause(75, 5, 40), (False, 0))        # Pro update
        self.assertEqual(supervise.next_pause(1, 5, 0), (False, 10))         # crash
        self.assertEqual(supervise.next_pause(1, 5, 10), (False, 20))        # again: longer
        self.assertEqual(supervise.next_pause(1, 5, 200), (False, 300))      # capped
        self.assertEqual(supervise.next_pause(1, 500, 200), (False, 10))     # ran fine for a while

    def test_loop(self):
        codes = iter([1, 75, 1, 0])
        sleeps = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(supervise, "log_dir", return_value=d):
            rc = supervise.main([], run=lambda: next(codes), sleep=sleeps.append,
                                clock=iter(range(0, 1000, 1)).__next__)
            self.assertFalse(os.path.exists(os.path.join(d, "supervisor.pid")))
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [10, 10])      # no pause after the update, which resets it

    def test_a_second_copy_exits_at_once(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(supervise, "log_dir", return_value=d):
            held = supervise.oscompat.lock_single(os.path.join(d, "supervisor.lock"))
            self.assertIsNotNone(held)
            ran = []
            if os.name == "nt":       # msvcrt locks are per file handle, also in one process
                self.assertEqual(supervise.main([], run=lambda: ran.append(1) or 0), 0)
                self.assertEqual(ran, [])
            held.close()
            self.assertEqual(supervise.main(["--once"], run=lambda: 7), 7)

    def test_once(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(supervise, "log_dir", return_value=d):
            self.assertEqual(supervise.main(["--once"], run=lambda: 3), 3)


class EnvTests(unittest.TestCase):
    def test_secrets_and_utf8_output(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "secrets.env"), "w", encoding="utf-8") as f:
                f.write('export TG_ALLOWED_USER_IDS="42"\nTG_AGENT_PROJECTS="a=C:\\\\x"\n')
            with mock.patch.object(supervise, "ROOT", d):
                env = supervise.bot_env({"PATH": "p"})
        self.assertEqual(env["TG_ALLOWED_USER_IDS"], "42")
        self.assertEqual(env["PATH"], "p")
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["TG_AGENT_SECRETS_FILE"], os.path.join(d, "secrets.env"))

    def test_runs_the_bot_and_writes_logs(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "bin"))
            with open(os.path.join(d, "bin", "bot.py"), "w", encoding="utf-8") as f:
                f.write("import sys\nprint('bot started \u2705')\nprint('oops', file=sys.stderr)\n"
                        "sys.exit(75)\n")
            with mock.patch.object(supervise, "ROOT", d):
                self.assertEqual(supervise.run_once(), 75)
            with open(os.path.join(d, "logs", "bot.out.log"), encoding="utf-8") as f:
                self.assertIn("bot started \u2705", f.read())
            with open(os.path.join(d, "logs", "bot.err.log"), encoding="utf-8") as f:
                self.assertIn("oops", f.read())


if __name__ == "__main__":
    unittest.main()
