"""agentbot/crashguard.py: what happens after the bot exits (one policy for systemd, launchd
and bin/supervise.py)."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import crashguard


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.secrets = os.path.join(self.dir, "secrets.env")
        with open(self.secrets, "w") as f:
            f.write('export TG_BOT_TOKEN="1:abc"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KICKAGENTS_CRASH_",
                                                                        "TG_"))}
        env["TG_AGENT_SECRETS_FILE"] = self.secrets
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = Clock()
        self.told = []
        self.sleeps = []
        self.err = io.StringIO()
        stderr = redirect_stderr(self.err)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def guard(self, login="L1"):
        return crashguard.Guard(path=os.path.join(self.dir, "logs", "crash-state.json"),
                                clock=self.clock, login=login,
                                notify=lambda kind, text: self.told.append((kind, text)))

    def run_once(self, g, code, ran=1):
        """One start and exit after `ran` seconds; returns (may restart, slept)."""
        self.sleeps = []
        self.assertTrue(g.before_start(sleep=self.sleeps.append))
        self.clock.now += sum(self.sleeps) + ran
        return g.after_exit(code), sum(self.sleeps)

    def test_pauses_double_up_to_five_minutes(self):
        g = self.guard()
        self.assertEqual([g.pause(n) for n in range(9)], [0, 10, 20, 40, 80, 160, 300, 300, 300])

    def test_crashes_wait_longer_each_time_then_it_gives_up(self):
        g = self.guard()
        slept = []
        for _ in range(7):
            again, s = self.run_once(g, 1)
            self.assertTrue(again)
            slept.append(s)
        self.assertEqual(slept, [0, 10, 20, 40, 80, 160, 300])
        again, _ = self.run_once(g, 1)                     # the 8th crash in a row
        self.assertFalse(again)
        self.assertEqual([k for k, _ in self.told], ["gave-up"])
        self.assertIn("8 times in a row", self.told[0][1])
        self.assertIn("kickagents stopped", self.err.getvalue())
        self.assertFalse(g.before_start(sleep=self.fail))  # the login task, a systemd restart

    def test_a_long_run_resets_the_count(self):
        g = self.guard()
        for _ in range(5):
            self.run_once(g, 1)
        again, _ = self.run_once(g, 1, ran=600)            # ran 10 minutes before crashing
        self.assertTrue(again)
        self.assertEqual(g.load()["crashes"], 1)
        _, slept = self.run_once(g, 1)
        self.assertEqual(slept, 10)

    def test_the_pause_already_waited_is_not_waited_again(self):
        g = self.guard()
        self.run_once(g, 1)
        self.run_once(g, 1)                                # next start in 20 s
        self.clock.now += 15                               # systemd's RestartSec took 15 s
        sleeps = []
        self.assertTrue(g.before_start(sleep=sleeps.append))
        self.assertEqual(sleeps, [5])

    def test_a_requested_restart_does_not_wait_and_keeps_the_count(self):
        g = self.guard()
        self.run_once(g, 1)
        self.assertEqual(self.run_once(g, 75), (True, 10))  # waits the crash's pause first
        _, slept = self.run_once(g, 1)                       # 75 then: right away
        self.assertEqual(slept, 0)
        self.assertEqual(g.load()["crashes"], 2)

    def test_a_clean_stop_forgets_the_crashes(self):
        g = self.guard()
        self.run_once(g, 1)
        for code in (0, 143, 130):
            self.assertEqual(self.run_once(g, code)[0], False)
            self.assertNotIn("crashes", g.load())
        self.assertEqual(self.told, [])

    def test_a_wrong_setting_stays_stopped_until_secrets_env_changes(self):
        g = self.guard()
        again, _ = self.run_once(g, 78)
        self.assertFalse(again)
        self.assertEqual(self.told[0][0], "config")
        self.assertIn("secrets.env", self.told[0][1])
        self.assertFalse(self.guard(login="L2").before_start(sleep=self.fail))  # a new login too
        self.assertIn("a setting in secrets.env is wrong", g.describe())
        with open(self.secrets, "a") as f:
            f.write('export TG_AGENT_DEFAULT_AGENT="claude"\n')
        self.assertTrue(g.before_start(sleep=self.fail))
        self.assertEqual(g.describe(), "")
        self.assertNotIn("stopped", g.load())
        self.assertEqual(len(self.told), 1)                # told once

    def test_a_rejected_token_is_not_restarted(self):
        g = self.guard()
        self.assertEqual(self.run_once(g, 77)[0], False)
        self.assertEqual(self.told[0][0], "token")
        self.assertIn("@BotFather", self.told[0][1])
        self.assertFalse(g.before_start(sleep=self.fail))

    def test_another_copy_gets_a_new_try_at_the_next_login(self):
        g = self.guard()
        self.assertEqual(self.run_once(g, 76)[0], False)
        self.assertEqual(self.told[0][0], "conflict")
        self.assertFalse(g.before_start(sleep=self.fail))            # same login
        self.assertTrue(self.guard(login="L2").before_start(sleep=self.fail))

    def test_gave_up_ends_at_the_next_login_or_where_logins_are_unknown(self):
        g = self.guard()
        for _ in range(8):
            self.run_once(g, 1)
        self.assertFalse(g.before_start(sleep=self.fail))
        self.assertTrue(self.guard(login=None).before_start(sleep=self.fail))  # macOS
        self.assertEqual(self.guard().load().get("crashes", 0), 0)   # a fresh count

    def test_the_exit_of_a_start_told_to_stay_stopped_keeps_the_stop(self):
        # systemd restarts once more after "gave up"; that start exits 0 at once and its
        # ExecStopPost must not count as a clean stop that forgets everything
        g = self.guard()
        for _ in range(8):
            self.run_once(g, 1)
        self.assertFalse(g.before_start(sleep=self.fail))
        self.assertFalse(g.after_exit(0))
        self.assertEqual(g.load()["stopped"]["kind"], "gave-up")
        self.assertIn("8 times in a row", g.describe())

    def test_a_clock_that_jumped_back_never_makes_the_pause_longer_than_5_minutes(self):
        g = self.guard()
        self.run_once(g, 1)
        self.clock.now -= 86400                            # the wall clock went back a day
        sleeps = []
        self.assertTrue(g.before_start(sleep=sleeps.append))
        self.assertEqual(sleeps, [300])

    def test_a_signal_from_popen_counts_like_its_shell_code(self):
        g = self.guard()
        self.assertFalse(self.run_once(g, -15)[0])         # SIGTERM: a clean stop
        self.assertNotIn("crashes", g.load())
        self.assertTrue(self.run_once(g, -9)[0])           # SIGKILL: a crash
        self.assertEqual(g.load()["crashes"], 1)

    def test_changing_secrets_env_also_ends_gave_up_and_conflict(self):
        # the owner touched the settings: that is a fresh try too (documented)
        g = self.guard()
        self.run_once(g, 76)
        self.assertFalse(g.before_start(sleep=self.fail))
        with open(self.secrets, "a") as f:
            f.write("export X=1\n")
        self.assertTrue(g.before_start(sleep=self.fail))

    def test_exec_bot_waits_then_becomes_the_bot_or_stays_stopped(self):
        g = self.guard()
        execs = []
        self.assertEqual(crashguard.exec_bot(["python3", "bin/bot.py"], guard=g,
                                             execv=lambda f, a: execs.append((f, a))), 0)
        self.assertEqual(execs, [("python3", ["python3", "bin/bot.py"])])
        g.after_exit(78)
        execs.clear()
        self.assertEqual(crashguard.exec_bot(["python3", "bin/bot.py"], guard=g,
                                             execv=lambda f, a: execs.append(1)), 0)
        self.assertEqual(execs, [])                        # exit 0: systemd leaves it

    def test_knobs_shorten_the_pauses_for_tests(self):
        with open(self.secrets, "a") as f:
            f.write('export KICKAGENTS_CRASH_BASE_SEC="1"\nexport KICKAGENTS_CRASH_MAX_SEC="2"\n')
        os.environ["KICKAGENTS_CRASH_GIVE_UP"] = "3"
        g = self.guard()
        self.assertEqual([g.pause(n) for n in range(4)], [0, 1, 2, 2])
        for _ in range(3):
            again, _ = self.run_once(g, 1)
        self.assertFalse(again)

    def test_a_state_file_that_cannot_be_written_never_stops_the_bot(self):
        g = self.guard()
        with mock.patch.object(crashguard.os, "replace", side_effect=OSError("read-only")):
            self.assertTrue(g.before_start(sleep=self.fail))
            self.assertTrue(g.after_exit(1))
        self.assertIn("cannot save", self.err.getvalue())

    def test_a_broken_state_file_counts_as_none(self):
        g = self.guard()
        os.makedirs(os.path.dirname(g.path))
        with open(g.path, "w") as f:
            f.write("{not json")
        self.assertTrue(g.before_start(sleep=self.fail))

    def test_wrong_types_in_the_state_file_count_as_none(self):
        g = self.guard()
        os.makedirs(os.path.dirname(g.path))
        for bad in ('{"started": "x", "resume_at": "x"}', '{"crashes": true}',
                    '{"stopped": "config"}', '[1]', '{"crashes": NaN}', '{"crashes": 1e308}',
                    '{"crashes": 10000000000}', '{"crashes": 2.5}', '{"resume_at": Infinity}'):
            with open(g.path, "w") as f:
                f.write(bad)
            self.assertEqual(g.load(), {}, bad)
            self.assertTrue(g.before_start(sleep=self.fail), bad)

    def test_exec_bot_starts_the_bot_even_when_crashguard_breaks(self):
        broken = mock.Mock()
        broken.before_start.side_effect = TypeError("bug")
        execs = []
        self.assertEqual(crashguard.exec_bot(["python3", "bin/bot.py"], guard=broken,
                                             execv=lambda f, a: execs.append(a)), 0)
        self.assertEqual(execs, [["python3", "bin/bot.py"]])
        self.assertIn("starting the bot anyway", self.err.getvalue())

    def test_clear_forgets_everything(self):
        g = self.guard()
        self.run_once(g, 78)
        with mock.patch.object(crashguard, "state_path", return_value=g.path):
            crashguard.clear()
        self.assertTrue(g.before_start(sleep=self.fail))


class OwnerNoticeTests(unittest.TestCase):
    def test_the_owners_get_one_telegram_message_except_for_a_rejected_token(self):
        sent = []

        def urlopen(req, timeout):
            sent.append((req.full_url, json.loads(req.data)))
            return io.BytesIO()

        env = {"TG_BOT_TOKEN": "1:abc", "TG_ALLOWED_USER_IDS": "7, 8",
               "TG_AGENT_API_BASE": "http://127.0.0.1:9", "TG_AGENT_SECRETS_FILE": "/nonexistent"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(crashguard.urllib.request, "urlopen", urlopen), \
                mock.patch.object(crashguard.oscompat, "notify") as desktop:
            g = crashguard.Guard(path=os.path.join(tempfile.mkdtemp(), "s.json"), login="L")
            g._notify("config", "kickagents stopped: x")
            g._notify("token", "kickagents stopped: y")
        self.assertEqual([u for u, _ in sent], ["http://127.0.0.1:9/bot1:abc/sendMessage"] * 2)
        self.assertEqual([b["chat_id"] for _, b in sent], [7, 8])
        self.assertTrue(sent[0][1]["text"].endswith("kickagents stopped: x"))
        self.assertEqual(desktop.call_count, 2)            # the desktop gets both


class NotifySwitchTests(unittest.TestCase):
    def test_no_notify_runs_nothing(self):
        from agentbot import oscompat
        with mock.patch.dict(os.environ, {"KICKAGENTS_NO_NOTIFY": "1"}), \
                mock.patch.object(oscompat.subprocess, "run") as run:
            oscompat.notify("t", "x")
        run.assert_not_called()


class CliTests(unittest.TestCase):
    def test_exit_code_from_systemd(self):
        f = crashguard._exit_code
        self.assertEqual(f("78", {}), 78)
        self.assertEqual(f("systemd", {"EXIT_CODE": "exited", "EXIT_STATUS": "77"}), 77)
        self.assertEqual(f("systemd", {"EXIT_CODE": "killed", "EXIT_STATUS": "TERM"}), 143)
        self.assertEqual(f("systemd", {"EXIT_CODE": "killed", "EXIT_STATUS": "KILL"}), 137)
        self.assertEqual(f("systemd", {"EXIT_CODE": "dumped", "EXIT_STATUS": "SEGV"}), 137)
        self.assertEqual(f("systemd", {}), 0)

    def test_commands(self):
        d = tempfile.mkdtemp()
        secrets = os.path.join(d, "secrets.env")
        with open(secrets, "w") as f:
            f.write("export A=1\n")
        path = os.path.join(d, "crash-state.json")
        env = {"TG_AGENT_SECRETS_FILE": secrets}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(crashguard, "state_path", return_value=path), \
                mock.patch.object(crashguard.Guard, "_notify"), \
                redirect_stderr(io.StringIO()):
            run = crashguard.main
            self.assertEqual(run(["before-start"]), 0)
            self.assertEqual(run(["after-exit", "78"]), crashguard.STAY_STOPPED)
            self.assertEqual(run(["before-start"]), crashguard.STAY_STOPPED)
            self.assertEqual(run(["config-changed"]), crashguard.STAY_STOPPED)   # not fixed yet
            out = io.StringIO()
            with redirect_stdout(out):
                run(["status"])
            self.assertIn("a setting in secrets.env is wrong", out.getvalue())
            with open(secrets, "a") as f:
                f.write("export B=2\n")
            self.assertEqual(run(["config-changed"]), 0)                         # start it
            self.assertEqual(run(["before-start"]), 0)
            self.assertEqual(run(["after-exit", "1"]), 0)
            self.assertEqual(run(["config-changed"]), crashguard.STAY_STOPPED)   # nothing to do
            self.assertEqual(run(["clear"]), 0)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(run(["nonsense"]), 2)



class FallbackTests(unittest.TestCase):
    """bin/crashguard.py when agentbot cannot be loaded (a broken update)."""

    def load(self, d):
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location("cg_cli", os.path.join(root, "bin",
                                                                             "crashguard.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.FALLBACK = os.path.join(d, "logs", "crash-fallback.json")
        return mod

    def test_8_starts_in_30_minutes_then_it_stays_stopped(self):
        d = tempfile.mkdtemp()
        mod = self.load(d)
        execs = []
        with mock.patch.object(mod.os, "execvp", lambda f, a: execs.append(a)), \
                redirect_stderr(io.StringIO()) as err:
            for _ in range(8):
                self.assertEqual(mod.fallback(["exec-bot", "python3", "bin/bot.py"]), 0)
            self.assertEqual(len(execs), 8)
            self.assertEqual(mod.fallback(["exec-bot", "python3", "bin/bot.py"]), 0)
            self.assertEqual(len(execs), 8)                # the 9th did not start it
            self.assertEqual(mod.fallback(["before-start"]), 3)
        self.assertIn("cannot load its own code", err.getvalue())
        self.assertEqual(mod.fallback(["config-changed"]), 3)
        self.assertEqual(mod.fallback(["clear"]), 0)
        self.assertEqual(mod.fallback(["before-start"]), 0)


class MacLoginTests(unittest.TestCase):
    def test_the_loginwindow_of_this_user(self):
        from agentbot import oscompat
        me = os.getuid() if hasattr(os, "getuid") else 0
        out = (f"{me + 1}   90 Mon  5 Oct 09:41:00 2026 /System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow\n"
               f"{me}  413 Mon  5 Oct 09:41:29 2026 /System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow\n"
               f"{me}  500 Mon  5 Oct 09:42:00 2026 /usr/bin/python3\n")
        run = lambda *a, **k: mock.Mock(stdout=out)  # noqa: E731
        with mock.patch.object(oscompat.os, "getuid", lambda: me, create=True):
            self.assertEqual(oscompat._loginwindow_session(run), "loginwindow-413-Mon-5-Oct-09:41:29-2026")
            self.assertIsNone(oscompat._loginwindow_session(lambda *a, **k: mock.Mock(stdout="")))


@unittest.skipIf(os.name == "nt", "Linux /proc layout")
class LoginIdTests(unittest.TestCase):
    def proc(self, entries):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        for pid, (argv, uid, start) in entries.items():
            os.makedirs(os.path.join(d, pid))
            with open(os.path.join(d, pid, "cmdline"), "wb") as f:
                f.write(b"\0".join(argv) + b"\0")
            with open(os.path.join(d, pid, "status"), "w") as f:
                f.write(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
            with open(os.path.join(d, pid, "stat"), "w") as f:
                f.write(f"{pid} (sys temd) S " + " ".join(["0"] * 18) + f" {start} 0 0\n")
        return d

    def test_the_users_systemd_manager_the_same_from_a_service_and_a_terminal(self):
        from agentbot import oscompat
        me = os.getuid()
        d = self.proc({"10": ([b"/usr/lib/systemd/systemd", b"--user"], me + 1, 5),
                       "20": ([b"/usr/lib/systemd/systemd", b"--user"], me, 777),
                       "30": ([b"/usr/bin/python3", b"bin/bot.py"], me, 900)})
        terminal = oscompat._user_manager({}, proc=d)
        service = oscompat._user_manager({"MANAGERPID": "20"}, proc=d)
        self.assertEqual(terminal, "20:777")
        self.assertEqual(service, terminal)
        self.assertEqual(oscompat._user_manager({}, proc=self.proc({})), "")


if __name__ == "__main__":
    unittest.main()
