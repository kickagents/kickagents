"""bin/supervise.py: keeps the bot running where there is no launchd/systemd (Windows)."""

import importlib.util
import os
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
        # background runs follow crashguard: a crash waits, a Pro update (75) does not and
        # keeps the count, a clean exit stops
        codes = iter([1, 75, 1, 0])
        sleeps = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(supervise, "log_dir", return_value=d):
            guard = supervise.crashguard.Guard(path=os.path.join(d, "crash-state.json"),
                                               clock=lambda: 1000.0, notify=self.fail, login="L")
            rc = supervise.main([], run=lambda: next(codes), sleep=sleeps.append,
                                clock=iter(range(0, 1000, 1)).__next__, guard=guard)
            self.assertFalse(os.path.exists(os.path.join(d, "supervisor.pid")))
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [10, 20])

    def test_a_wrong_setting_is_not_restarted_and_the_login_task_leaves_it(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(supervise, "log_dir", return_value=d):
            told = []
            guard = supervise.crashguard.Guard(path=os.path.join(d, "crash-state.json"),
                                               clock=lambda: 1000.0, login="L",
                                               notify=lambda kind, text: told.append(kind))
            runs = []
            self.assertEqual(supervise.main([], run=lambda: runs.append(1) or 78,
                                            sleep=self.fail, guard=guard), 0)
            self.assertEqual(supervise.main([], run=self.fail, sleep=self.fail, guard=guard), 0)
        self.assertEqual((runs, told), ([1], ["config"]))

    def test_a_crashguard_bug_never_stops_the_bot(self):
        broken = mock.Mock()
        broken.before_start.side_effect = ValueError("bug")
        broken.after_exit.side_effect = ValueError("bug")
        safe = supervise._SafeGuard(broken)
        with mock.patch("sys.stderr"):
            self.assertTrue(safe.before_start(sleep=self.fail))
            self.assertTrue(safe.after_exit(1))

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


@unittest.skipIf(os.name == "nt", "POSIX stop and status (start.sh on Linux without systemd)")
class StopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(supervise, "log_dir", return_value=self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, supervise, "_stopping", False)

    def write_pid(self, pid):
        with open(os.path.join(self.tmp.name, "supervisor.pid"), "w") as f:
            f.write(str(pid))

    def test_running_pid_goes_by_the_lock(self):
        self.write_pid(4242)
        self.assertIsNone(supervise.running_pid())          # stale file, nobody holds the lock
        self.assertEqual(supervise.main(["--status"]), 1)
        self.assertFalse(supervise.stop())
        held = supervise.oscompat.lock_single(os.path.join(self.tmp.name, "supervisor.lock"))
        try:
            self.assertEqual(supervise.running_pid(), 4242)
            self.write_pid("garbage")
            self.assertIsNone(supervise.running_pid())
        finally:
            held.close()

    def test_stop_signals_and_waits_for_the_lock(self):
        self.write_pid(4242)
        held = supervise.oscompat.lock_single(os.path.join(self.tmp.name, "supervisor.lock"))
        kills = []

        def fake_kill(pid, sig):
            kills.append((pid, sig))
            held.close()                                     # the supervisor exits

        with mock.patch.object(supervise.os, "kill", fake_kill):
            self.assertTrue(supervise.stop(sleep=lambda s: None))
        self.assertEqual(kills, [(4242, supervise.signal.SIGTERM)])

    def test_stop_kills_the_session_when_it_hangs(self):
        self.write_pid(4242)
        held = supervise.oscompat.lock_single(os.path.join(self.tmp.name, "supervisor.lock"))
        self.addCleanup(held.close)
        clock = iter(range(0, 100)).__next__
        with mock.patch.object(supervise.os, "kill") as kill, \
                mock.patch.object(supervise.os, "killpg") as killpg:
            self.assertTrue(supervise.stop(wait=3, sleep=lambda s: None, clock=clock))
        kill.assert_called_once_with(4242, supervise.signal.SIGTERM)
        killpg.assert_called_once_with(4242, supervise.signal.SIGKILL)

    def test_sigterm_stops_the_bot_and_does_not_restart_it(self):
        child = mock.Mock()
        child.poll.return_value = None

        def run():
            supervise._child = child
            try:
                supervise._on_sigterm(supervise.signal.SIGTERM, None)
                return -15
            finally:
                supervise._child = None

        before = supervise.signal.getsignal(supervise.signal.SIGTERM)
        self.assertEqual(supervise.main([], run=run, sleep=self.fail), 0)
        child.terminate.assert_called_once_with()
        self.assertIs(supervise.signal.getsignal(supervise.signal.SIGTERM), before)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "supervisor.pid")))

    def test_detached_start_waits_out_a_status_probe(self):
        # start.sh polls --status (which holds the lock for a moment) while this starts
        held = supervise.oscompat.lock_single(os.path.join(self.tmp.name, "supervisor.lock"))
        sleeps = []

        def sleep(sec):
            sleeps.append(sec)
            if len(sleeps) == 2:
                held.close()

        with mock.patch.object(supervise.os, "setsid") as setsid:
            self.assertEqual(supervise.main(["--detach", "--once"], run=lambda: 5,
                                            sleep=sleep), 5)
        setsid.assert_called_once_with()
        self.assertEqual(len(sleeps), 2)

    def test_detached_start_gives_up_when_another_copy_runs(self):
        held = supervise.oscompat.lock_single(os.path.join(self.tmp.name, "supervisor.lock"))
        self.addCleanup(held.close)
        with mock.patch.object(supervise.os, "setsid"):
            self.assertEqual(supervise.main(["--detach"], run=self.fail,
                                            sleep=lambda s: None), 0)

    def test_sigterm_while_waiting_after_a_crash_exits_at_once(self):
        with self.assertRaises(SystemExit):
            supervise._on_sigterm(supervise.signal.SIGTERM, None)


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

    def test_the_bot_is_told_whether_exiting_restarts_it(self):
        seen = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(supervise, "ROOT", d), \
                mock.patch.object(supervise, "_mode", "restart"):
            def run():
                seen.append(supervise.bot_env({})["KICKAGENTS_SUPERVISOR"])
                return 0
            supervise.main(["--once"], run=run)
            self.assertEqual(seen, ["once"])
            self.assertEqual(supervise.bot_env({})["KICKAGENTS_SUPERVISOR"], "once")
            supervise._mode = "restart"
            self.assertEqual(supervise.bot_env({})["KICKAGENTS_SUPERVISOR"], "restart")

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
