"""LaunchAgent restart policy (live E2E: a crashed bot stayed down): launchd starts the
bot again after a crash or a requested restart (exit 75 after a Pro update), not after a
clean stop or "Quit kickagents" (SIGTERM)."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(sys.platform == "darwin", "launchd is macOS only")
@unittest.skipIf(os.name == "nt", "macOS LaunchAgent and start.sh (bash)")
class LaunchAgentPlistTests(unittest.TestCase):
    def install(self, env_extra=None, secrets=""):
        with tempfile.TemporaryDirectory() as d:
            app = os.path.join(d, "app")
            os.makedirs(os.path.join(app, "bin"))
            shutil.copy(os.path.join(ROOT, "bin", "install-macos-launchagent.sh"),
                        os.path.join(app, "bin"))
            with open(os.path.join(app, "secrets.env"), "w") as f:
                f.write(secrets + 'export TG_AGENT_LAUNCHD_LABEL="com.test.kick"\n')
            fake = os.path.join(d, "fakebin")
            os.makedirs(fake)
            with open(os.path.join(fake, "launchctl"), "w") as f:
                f.write("#!/bin/sh\nexit 1\n")             # nothing loaded, nothing started
            os.chmod(os.path.join(fake, "launchctl"), 0o755)
            home = os.path.join(d, "home")
            os.makedirs(home)
            env = dict(os.environ, HOME=home, PATH=fake + os.pathsep + os.environ["PATH"],
                       **(env_extra or {}))
            env.pop("TG_AGENT_LAUNCHD_KEEPALIVE", None)
            env.update(env_extra or {})
            subprocess.run(["bash", os.path.join(app, "bin", "install-macos-launchagent.sh")],
                           env=env, capture_output=True, text=True)
            with open(os.path.join(home, "Library", "LaunchAgents", "com.test.kick.plist"),
                      "rb") as f:
                return plistlib.load(f)

    def test_default_restarts_after_a_crash_only(self):
        self.assertEqual(self.install()["KeepAlive"], {"SuccessfulExit": False})

    def test_a_new_install_from_the_template_restarts_after_a_crash(self):
        # the template once said KEEPALIVE="0": a crashed bot stayed down until the next login
        with open(os.path.join(ROOT, "templates", "secrets.env.example")) as f:
            template = f.read()
        plist = self.install(secrets=template)
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(plist["EnvironmentVariables"]["KICKAGENTS_SUPERVISOR"], "restart")

    def test_tells_pro_whether_exit_75_brings_the_bot_back(self):
        def mode(keep_alive=None):
            extra = {"TG_AGENT_LAUNCHD_KEEPALIVE": keep_alive} if keep_alive else None
            return self.install(extra)["EnvironmentVariables"]["KICKAGENTS_SUPERVISOR"]
        self.assertEqual(mode(), "restart")
        self.assertEqual(mode("1"), "restart")
        self.assertEqual(mode("0"), "once")             # KeepAlive off: nothing restarts it

    def test_tells_start_sh_what_keepalive_means(self):
        kind = lambda v=None: self.install({"TG_AGENT_LAUNCHD_KEEPALIVE": v} if v else None)[  # noqa: E731
            "EnvironmentVariables"]["KICKAGENTS_LAUNCHD_KEEPALIVE"]
        self.assertEqual((kind(), kind("1"), kind("0")), ("auto", "always", "never"))

    def test_explicit_settings_still_work(self):
        self.assertIs(self.install({"TG_AGENT_LAUNCHD_KEEPALIVE": "1"})["KeepAlive"], True)
        self.assertIs(self.install({"TG_AGENT_LAUNCHD_KEEPALIVE": "0"})["KeepAlive"], False)


@unittest.skipIf(os.name == "nt", "macOS LaunchAgent and start.sh (bash)")
class ForegroundExitCodeTests(unittest.TestCase):
    """start.sh --foreground reports how the bot ended: launchd decides from that."""

    def run_bot(self, body):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(ROOT, "start.sh"), d)
            os.makedirs(os.path.join(d, "bin"))
            with open(os.path.join(d, "bin", "bot.py"), "w") as f:
                f.write(body)
            with open(os.path.join(d, "secrets.env"), "w") as f:
                f.write('export TG_AGENT_MENU_BAR="0"\n')
            return subprocess.run(["bash", os.path.join(d, "start.sh"), "--foreground"],
                                  capture_output=True, timeout=30).returncode

    def test_quit_by_sigterm_is_a_clean_stop(self):
        self.assertEqual(self.run_bot(
            "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"), 0)

    def test_crash_and_requested_restart_are_not(self):
        self.assertNotEqual(self.run_bot("raise SystemExit(1)\n"), 0)
        self.assertEqual(self.run_bot("raise SystemExit(75)\n"), 75)
        self.assertNotEqual(self.run_bot(
            "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"), 0)



@unittest.skipIf(os.name == "nt", "macOS LaunchAgent and start.sh (bash)")
class LaunchdCrashGuardTests(unittest.TestCase):
    """Under launchd (KICKAGENTS_SUPERVISOR set by the plist) start.sh asks crashguard:
    a wrong setting ends with exit 0, so KeepAlive {SuccessfulExit: false} leaves it, and
    the next start (a login, the secrets.env watcher) does not run the bot until
    secrets.env changed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = self.tmp.name
        shutil.copy(os.path.join(ROOT, "start.sh"), d)
        os.makedirs(os.path.join(d, "bin"))
        os.makedirs(os.path.join(d, "logs"))
        shutil.copy(os.path.join(ROOT, "bin", "crashguard.py"), os.path.join(d, "bin"))
        os.symlink(os.path.join(ROOT, "agentbot"), os.path.join(d, "agentbot"))
        with open(os.path.join(d, "secrets.env"), "w") as f:
            f.write('export TG_AGENT_MENU_BAR="0"\n')

    def start_bot(self, body, keepalive="auto"):
        self.keepalive = keepalive
        with open(os.path.join(self.d, "bin", "bot.py"), "w") as f:
            f.write("open('ran', 'a').write('x')\n" + body)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_")}
        fake = os.path.join(self.d, "fakebin")
        os.makedirs(fake, exist_ok=True)
        with open(os.path.join(fake, "launchctl"), "w") as f:
            log = os.path.join(self.d, "launchctl.log")
            f.write(f'#!/bin/sh\necho "$@" >> "{log}"\n')
        os.chmod(os.path.join(fake, "launchctl"), 0o755)
        env.update(KICKAGENTS_SUPERVISOR="restart", KICKAGENTS_LAUNCHD_KEEPALIVE=self.keepalive,
                   KICKAGENTS_NO_NOTIFY="1",           # no osascript popup (or hang) in tests
                   PATH=fake + os.pathsep + env.get("PATH", ""),
                   TG_AGENT_SECRETS_FILE=os.path.join(self.d, "secrets.env"))
        r = subprocess.run(["bash", os.path.join(self.d, "start.sh"), "--foreground"],
                           cwd=self.d, capture_output=True, text=True, timeout=60, env=env)
        return r.returncode

    def ran(self):
        try:
            with open(os.path.join(self.d, "ran")) as f:
                return len(f.read())
        except OSError:
            return 0

    def test_a_wrong_setting_exits_0_and_stays_stopped_until_secrets_change(self):
        self.assertEqual(self.start_bot("raise SystemExit(78)\n"), 0)
        self.assertEqual(self.start_bot("raise SystemExit(78)\n"), 0)
        self.assertEqual(self.ran(), 1)                       # the second start ran nothing
        with open(os.path.join(self.d, "secrets.env"), "a") as f:
            f.write('export TG_AGENT_DEFAULT_AGENT="claude"\n')
        self.assertEqual(self.start_bot("raise SystemExit(0)\n"), 0)
        self.assertEqual(self.ran(), 2)

    def launchctl_calls(self):
        import time
        time.sleep(0.5)                                     # the bootout runs in the background
        try:
            with open(os.path.join(self.d, "launchctl.log")) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def test_keepalive_always_unloads_the_job_instead_of_respawning_it(self):
        # TG_AGENT_LAUNCHD_KEEPALIVE=1: launchd restarts even an exit 0, so the job unloads
        self.assertEqual(self.start_bot("raise SystemExit(78)\n", keepalive="always"), 0)
        self.assertTrue(any(c.startswith("bootout ") for c in self.launchctl_calls()))

    def test_default_keepalive_just_exits_0(self):
        self.assertEqual(self.start_bot("raise SystemExit(78)\n"), 0)
        self.assertEqual(self.launchctl_calls(), [])

    def test_a_crash_is_still_reported_to_launchd(self):
        self.assertEqual(self.start_bot("raise SystemExit(1)\n"), 1)  # launchd restarts it
        with open(os.path.join(self.d, "logs", "crash-state.json")) as f:
            self.assertEqual(__import__("json").load(f)["crashes"], 1)


if __name__ == "__main__":
    unittest.main()
