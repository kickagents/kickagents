"""start.sh daemon / stop / restart / status on each system.

start.sh runs in a copy of the repo with fake uname, launchctl and systemctl on PATH that
log every call, so the tests pin the exact service-manager calls of each branch:

- macOS (launchd): must stay exactly what it was before Linux support (owner requirement);
- Linux with a systemd user manager and the unit install.sh writes: systemctl --user;
- Linux without one (containers, WSL): bin/supervise.py in the background, run for real
  with a stub bot.
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LABEL = "com.test.kick"

FAKE_LAUNCHCTL = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
  print)
    [[ -f "$FAKE_LOADED" ]] || exit 113
    echo "fake-launchd = {"
    echo "    state = running"
    echo "}"
    ;;
  bootout) rm -f "$FAKE_LOADED" ;;
  bootstrap) touch "$FAKE_LOADED" ;;
esac
exit 0
'''

FAKE_SYSTEMCTL = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *show-environment*) [[ "${FAKE_NO_USER_BUS:-0}" == "1" ]] && exit 1; echo "PATH=/usr/bin" ;;
  *" status "*) echo "kickagents.service - kickagents Telegram bot"
                echo "     Active: inactive (dead)"; exit 3 ;;
esac
exit 0
'''

STUB_BOT = r'''import os, sys, time
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "logs", "bot.pid"), "w") as f:
    f.write(str(os.getpid()))
time.sleep(120)
'''


def _exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0); ps shows its state
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


def _wait_dead(pid, sec=10):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "start.sh is bash")
class StartScriptTests(unittest.TestCase):
    APP_NAME = "app"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.app = os.path.join(d, self.APP_NAME)
        os.makedirs(os.path.join(self.app, "bin"))
        os.makedirs(os.path.join(self.app, "logs"))
        shutil.copy(os.path.join(ROOT, "start.sh"), self.app)
        for name in ("install-macos-launchagent.sh", "uninstall-macos-launchagent.sh",
                     "supervise.py"):
            shutil.copy(os.path.join(ROOT, "bin", name), os.path.join(self.app, "bin"))
        os.symlink(os.path.join(ROOT, "agentbot"), os.path.join(self.app, "agentbot"))
        with open(os.path.join(self.app, "bin", "bot.py"), "w") as f:
            f.write(STUB_BOT)
        with open(os.path.join(self.app, "secrets.env"), "w") as f:
            f.write(f'export TG_AGENT_LAUNCHD_LABEL="{LABEL}"\nexport TG_AGENT_MENU_BAR="0"\n')
        self.fakebin = os.path.join(d, "fakebin")
        os.makedirs(self.fakebin)
        _exe(os.path.join(self.fakebin, "uname"), '#!/bin/sh\necho "$FAKE_UNAME"\n')
        _exe(os.path.join(self.fakebin, "launchctl"), FAKE_LAUNCHCTL)
        _exe(os.path.join(self.fakebin, "systemctl"), FAKE_SYSTEMCTL)
        self.home = os.path.join(d, "home")
        os.makedirs(self.home)
        self.log = os.path.join(d, "calls.log")
        self.loaded = os.path.join(d, "loaded")
        self.domain = f"gui/{os.getuid()}"
        self.real_app = os.path.realpath(self.app)
        self.plist = os.path.join(self.home, "Library", "LaunchAgents", LABEL + ".plist")

    def tearDown(self):
        # never leave a background supervisor behind
        subprocess.run([sys.executable, os.path.join(self.app, "bin", "supervise.py"),
                        "--stop"], capture_output=True, timeout=30)
        self.tmp.cleanup()

    def unit_file(self):
        unit_dir = os.path.join(self.home, ".config", "systemd", "user")
        os.makedirs(unit_dir, exist_ok=True)
        open(os.path.join(unit_dir, "kickagents.service"), "w").close()

    def start(self, mode, uname="Darwin", loaded=False, user_bus=True):
        if loaded:
            open(self.loaded, "w").close()
        if os.path.exists(self.log):
            os.remove(self.log)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, FAKE_LOG=self.log, FAKE_UNAME=uname,
                   FAKE_LOADED=self.loaded, FAKE_NO_USER_BUS="0" if user_bus else "1")
        r = subprocess.run(["bash", os.path.join(self.app, "start.sh"), mode],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env, timeout=60)
        calls = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                calls = f.read().splitlines()
        self.config_calls = [c for c in calls if ".config" in c]   # the secrets.env watcher
        return r, [c for c in calls if ".config" not in c]

    # --- macOS: exactly what start.sh did before Linux support -----------------------

    def test_macos_stop_unloads_and_removes_the_agent(self):
        r, calls = self.start("stop", loaded=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        target = f"{self.domain}/{LABEL}"
        self.assertEqual(calls, [f"print {target}", f"bootout {target}", f"print {target}"])
        self.assertEqual(r.stdout, f"Removed LaunchAgent: {LABEL}\n"
                                   f"Plist removed: {self.plist}\n"
                                   f"App directory left intact: {self.real_app}\n")

    def test_macos_stop_when_not_loaded(self):
        r, calls = self.start("stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, [f"print {self.domain}/{LABEL}"])

    def test_macos_daemon_installs_the_agent(self):
        r, calls = self.start("daemon")
        self.assertEqual(r.returncode, 0, r.stderr)
        target = f"{self.domain}/{LABEL}"
        self.assertEqual(calls, [f"print {target}", f"bootstrap {self.domain} {self.plist}",
                                 f"kickstart {target}"])
        self.assertEqual(r.stdout, f"Installed LaunchAgent: {LABEL}\nPlist: {self.plist}\n"
                                   f"Stop and remove: {self.real_app}/start.sh stop\n")
        self.assertTrue(os.path.isfile(self.plist))

    def test_macos_restart_unloads_then_installs(self):
        r, calls = self.start("restart", loaded=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        target = f"{self.domain}/{LABEL}"
        self.assertEqual(calls, [f"print {target}", f"bootout {target}", f"print {target}",
                                 f"print {target}", f"bootstrap {self.domain} {self.plist}",
                                 f"kickstart {target}"])
        self.assertIn("Removed LaunchAgent", r.stdout)
        self.assertIn("Installed LaunchAgent", r.stdout)

    def test_macos_status(self):
        target = f"{self.domain}/{LABEL}"
        r, calls = self.start("status", loaded=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, [f"print {target}", f"print {target}"])
        self.assertEqual(r.stdout, f"LaunchAgent is loaded: {LABEL}\n"
                                   "fake-launchd = {\n    state = running\n}\n")
        os.remove(self.loaded)
        r, calls = self.start("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, [f"print {target}"])
        self.assertEqual(r.stdout, f"LaunchAgent is not loaded: {LABEL}\n")

    def test_macos_never_uses_systemd_or_the_supervisor(self):
        self.unit_file()
        for mode in ("daemon", "status", "restart", "stop"):
            r, calls = self.start(mode)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse([c for c in calls if c.startswith("--user")], (mode, calls))
        self.assertFalse(os.path.exists(os.path.join(self.app, "logs", "bot.pid")))

    def test_macos_help_is_unchanged(self):
        r, _ = self.start("--help")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.endswith(
            "Default comes from TG_AGENT_START_MODE in secrets.env. If unset, default is ask.\n"))
        self.assertNotIn("systemd", r.stdout)

    # --- Linux with a systemd user manager ---------------------------------------------

    def test_linux_systemd_calls(self):
        self.unit_file()
        bus = "--user show-environment"
        expected = {
            "stop": "--user stop kickagents.service",
            "restart": "--user restart kickagents.service",
            "daemon": "--user start kickagents.service",
            "status": "--user --no-pager status kickagents.service",
        }
        for mode, call in expected.items():
            r, calls = self.start(mode, uname="Linux")
            self.assertEqual(r.returncode, 0, (mode, r.stdout, r.stderr))
            self.assertEqual(calls, [bus, call], mode)
        # status of a stopped service (systemctl exits 3) is still a useful report
        r, _ = self.start("status", uname="Linux")
        self.assertIn("Active: inactive (dead)", r.stdout)
        self.assertIn("journalctl --user -u kickagents", r.stdout)

    def test_service_mode_makes_the_bot_the_main_process(self):
        """The systemd unit runs `start.sh service`: the bot replaces the shell, so killing
        the service's main process can never leave a second, unsupervised bot behind
        (CORE-E2E-28 found two bots after `kill -9` of start.sh in `terminal` mode)."""
        with open(os.path.join(self.app, "bin", "bot.py"), "w") as f:
            f.write("import os\nprint(os.getpid(), flush=True)\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, FAKE_LOG=self.log, FAKE_UNAME="Linux")
        p = subprocess.Popen(["bash", os.path.join(self.app, "start.sh"), "service"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                             env=env)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(out.strip(), str(p.pid))

    def test_macos_daemon_and_stop_handle_the_secrets_watcher(self):
        r, _ = self.start("daemon")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        watcher = os.path.join(self.home, "Library", "LaunchAgents", f"{LABEL}.config.plist")
        self.assertTrue(os.path.exists(watcher))
        with open(watcher, "rb") as f:
            plist = __import__("plistlib").load(f)
        self.assertEqual(plist["ProgramArguments"][-1], "config-changed")
        self.assertEqual(plist["WatchPaths"], [os.path.join(os.path.realpath(self.app), "secrets.env")])
        self.assertNotIn("RunAtLoad", plist)
        self.assertTrue(any(c.startswith("bootstrap ") for c in self.config_calls))
        r, _ = self.start("stop", loaded=True)
        self.assertFalse(os.path.exists(watcher))
        self.assertIn(f"bootout {self.domain}/{LABEL}.config", self.config_calls)

    def test_service_mode_stays_stopped_when_crashguard_says_so(self):
        # crashguard's exec-bot exits 0 instead of becoming the bot: a wrong setting or a
        # rejected token stopped it; systemd's Restart=on-failure leaves a clean exit alone
        os.makedirs(os.path.join(self.app, "bin"), exist_ok=True)
        with open(os.path.join(self.app, "bin", "crashguard.py"), "w") as f:
            f.write("import sys\nsys.exit(0)  # ping answers, exec-bot stays stopped\n")
        with open(os.path.join(self.app, "bin", "bot.py"), "w") as f:
            f.write("print('BOT RAN')\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, FAKE_LOG=self.log, FAKE_UNAME="Linux")
        r = subprocess.run(["bash", os.path.join(self.app, "start.sh"), "service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("BOT RAN", r.stdout)

    def test_service_mode_runs_the_bot_when_crashguard_itself_fails(self):
        os.makedirs(os.path.join(self.app, "bin"), exist_ok=True)
        with open(os.path.join(self.app, "bin", "crashguard.py"), "w") as f:
            f.write("raise RuntimeError('broken')\n")
        with open(os.path.join(self.app, "bin", "bot.py"), "w") as f:
            f.write("print('BOT RAN')\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, FAKE_LOG=self.log, FAKE_UNAME="Linux")
        r = subprocess.run(["bash", os.path.join(self.app, "start.sh"), "service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertIn("BOT RAN", r.stdout)

    def test_service_mode_runs_the_bot_through_crashguard_as_one_process(self):
        # the real crashguard: it waits (no pause here) and execs the bot, same pid
        shutil.copy(os.path.join(ROOT, "bin", "crashguard.py"), os.path.join(self.app, "bin"))
        with open(os.path.join(self.app, "bin", "bot.py"), "w") as f:
            f.write("import os\nprint(os.getpid(), flush=True)\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, FAKE_LOG=self.log, FAKE_UNAME="Linux")
        p = subprocess.Popen(["bash", os.path.join(self.app, "start.sh"), "service"],
                             cwd=self.app, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             text=True, env=env)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(out.strip(), str(p.pid))

    def test_stop_forgets_crashguard_state(self):
        # stopped by the owner: a later secrets.env edit must not start it through an old stop
        shutil.copy(os.path.join(ROOT, "bin", "crashguard.py"), os.path.join(self.app, "bin"))
        state = os.path.join(self.app, "logs", "crash-state.json")
        with open(state, "w") as f:
            f.write('{"stopped": {"kind": "config", "secrets": "x"}}')
        self.unit_file()
        self.start("stop", uname="Linux")
        self.assertFalse(os.path.exists(state))

    def test_linux_never_uses_launchd(self):
        self.unit_file()
        for mode in ("daemon", "status", "restart", "stop"):
            _, calls = self.start(mode, uname="Linux")
            self.assertFalse([c for c in calls if not c.startswith("--user")], (mode, calls))

    def test_linux_help_mentions_systemd(self):
        r, _ = self.start("--help", uname="Linux")
        self.assertIn("kickagents.service", r.stdout)

    # --- Linux without systemd: the background supervisor --------------------------------

    def read_pid(self, name):
        with open(os.path.join(self.app, "logs", name)) as f:
            return int(f.read().strip())

    def wait_bot_pid(self):
        path = os.path.join(self.app, "logs", "bot.pid")
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if os.path.exists(path) and os.path.getsize(path):
                return self.read_pid("bot.pid")
            time.sleep(0.1)
        self.fail("the stub bot did not start")

    def test_linux_without_systemd_runs_the_supervisor(self, user_bus=False):
        r, calls = self.start("status", uname="Linux", user_bus=user_bus)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("kickagents is not running", r.stdout)

        r, calls = self.start("daemon", uname="Linux", user_bus=user_bus)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("running in the background (pid", r.stdout)
        sup = self.read_pid("supervisor.pid")
        bot = self.wait_bot_pid()
        self.assertTrue(_alive(sup) and _alive(bot))
        self.assertIn(f"(pid {sup}, no systemd)", r.stdout)
        self.assertFalse([c for c in calls if "show-environment" not in c], calls)

        r, _ = self.start("status", uname="Linux", user_bus=user_bus)
        self.assertIn(f"kickagents is running in the background (pid {sup}, no systemd)",
                      r.stdout)
        r, _ = self.start("daemon", uname="Linux", user_bus=user_bus)
        self.assertIn(f"already running in the background (pid {sup})", r.stdout)

        os.remove(os.path.join(self.app, "logs", "bot.pid"))
        r, _ = self.start("restart", uname="Linux", user_bus=user_bus)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(_wait_dead(sup) and _wait_dead(bot), "restart left the old bot")
        sup2 = self.read_pid("supervisor.pid")
        bot2 = self.wait_bot_pid()
        self.assertNotEqual(sup2, sup)

        r, _ = self.start("stop", uname="Linux", user_bus=user_bus)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "kickagents stopped.\n")
        self.assertTrue(_wait_dead(sup2), "supervisor still running")
        self.assertTrue(_wait_dead(bot2), "bot still running")
        self.assertFalse(os.path.exists(os.path.join(self.app, "logs", "supervisor.pid")))

        r, _ = self.start("stop", uname="Linux", user_bus=user_bus)
        self.assertEqual(r.stdout, "kickagents is not running.\n")
        r, _ = self.start("status", uname="Linux", user_bus=user_bus)
        self.assertIn("kickagents is not running", r.stdout)

    def test_linux_systemd_without_the_unit_uses_the_supervisor(self):
        # a user manager runs, but install.sh did not set up the service (--no-start)
        self.test_linux_without_systemd_runs_the_supervisor(user_bus=True)

    def test_a_stale_pid_file_is_not_a_running_bot(self):
        with open(os.path.join(self.app, "logs", "supervisor.pid"), "w") as f:
            f.write(str(os.getpid()))         # alive, but not holding the lock
        r, _ = self.start("status", uname="Linux", user_bus=False)
        self.assertIn("kickagents is not running", r.stdout)
        r, _ = self.start("stop", uname="Linux", user_bus=False)
        self.assertEqual(r.stdout, "kickagents is not running.\n")


class StartScriptOddPathTests(StartScriptTests):
    """The same from a folder with spaces and characters a shell would misread."""
    APP_NAME = 'my kick agents 100% $HOME "q"'


if __name__ == "__main__":
    unittest.main()
