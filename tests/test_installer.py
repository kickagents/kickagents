"""install.sh shell logic: token check retries and service restart on re-install.

install.sh runs in a copy of the repo with a stub setup_helper.py and fake uname,
systemctl and launchctl on PATH, so nothing touches the network, the real secrets.env
or the real service manager.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "123456:AAgood-token"

STUB_HELPER = r'''#!/usr/bin/env python3
import json, os, secrets, sys
state_path = os.environ["STUB_STATE"]
state = json.load(open(state_path))
cmd = sys.argv[1]
if cmd == "get":
    print(state["env"].get(sys.argv[2], ""))
elif cmd == "set":
    state["env"][sys.argv[2]] = sys.stdin.read().strip()
elif cmd == "bot-username":
    state["checked"].append(sys.stdin.read())
    code = state["codes"].pop(0) if state["codes"] else 0
    if code == 0:
        print("my_bot")
    elif code == 3:
        print("timed out")
elif cmd == "new-code":
    code = 0
    print("pair-code")
else:
    code = 0
json.dump(state, open(state_path, "w"))
sys.exit(code if cmd == "bot-username" else 0)
'''

FAKE_SYSTEMCTL = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
if [[ "$*" == *show-environment* ]]; then
  [[ "${FAKE_NO_USER_BUS:-0}" == "1" ]] && exit 1
  exit 0
fi
if [[ "$*" == *is-active* ]]; then
  [[ "${FAKE_ACTIVE:-0}" == "1" ]] && exit 0
  exit 3
fi
exit 0
'''

FAKE_LAUNCHCTL = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
  print) [[ -f "$FAKE_LOADED" ]] && exit 0; exit 113 ;;
  bootout) rm -f "$FAKE_LOADED" ;;
  bootstrap) touch "$FAKE_LOADED" ;;
esac
exit 0
'''


def _exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def systemd_exec_argv(value):
    """ExecStart= as systemd reads it (systemd.service "Command lines"): `%%` is a literal
    `%`, words split on spaces, double quotes group, `\\` and `\"` escape, `$$` is `$`."""
    value = value.replace("%%", "\0")
    no_lone_percent = "%" not in value
    words, cur, quoted, i, in_word = [], "", False, 0, False
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value):
            cur += value[i + 1]
            i += 2
            in_word = True
            continue
        if c == '"':
            quoted = not quoted
            in_word = True
        elif c == " " and not quoted:
            if in_word:
                words.append(cur)
            cur, in_word = "", False
        else:
            cur += c
            in_word = True
        i += 1
    if in_word:
        words.append(cur)
    assert no_lone_percent and not quoted, value
    return [w.replace("$$", "\1").replace("$", "\2").replace("\1", "$")
            .replace("\0", "%") for w in words]


@unittest.skipIf(sys.platform.startswith("win") or not shutil.which("bash"), "needs bash")
class InstallScriptTests(unittest.TestCase):
    APP_NAME = "app"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.app = os.path.join(d, self.APP_NAME)
        os.makedirs(os.path.join(self.app, "bin"))
        os.makedirs(os.path.join(self.app, "templates"))
        shutil.copy(os.path.join(ROOT, "install.sh"), self.app)
        for name in ("install-macos-launchagent.sh",):
            shutil.copy(os.path.join(ROOT, "bin", name), os.path.join(self.app, "bin"))
        shutil.copy(os.path.join(ROOT, "templates", "secrets.env.example"),
                    os.path.join(self.app, "templates"))
        _exe(os.path.join(self.app, "bin", "setup_helper.py"), STUB_HELPER)
        self.fakebin = os.path.join(d, "fakebin")
        os.makedirs(self.fakebin)
        _exe(os.path.join(self.fakebin, "uname"), '#!/bin/sh\necho "$FAKE_UNAME"\n')
        _exe(os.path.join(self.fakebin, "claude"), "#!/bin/sh\nexit 0\n")
        _exe(os.path.join(self.fakebin, "systemctl"), FAKE_SYSTEMCTL)
        _exe(os.path.join(self.fakebin, "launchctl"), FAKE_LAUNCHCTL)
        self.home = os.path.join(d, "home")
        os.makedirs(self.home)
        self.state = os.path.join(d, "state.json")
        self.log = os.path.join(d, "calls.log")
        self.loaded = os.path.join(d, "loaded")

    def tearDown(self):
        self.tmp.cleanup()

    def run_install(self, env_vars=None, codes=(), stdin="", uname="Linux", active=False,
                    loaded=False, args=("--no-brand",), app=False, user_bus=True):
        with open(self.state, "w") as f:
            json.dump({"env": dict(env_vars or {}), "codes": list(codes), "checked": []}, f)
        if loaded:
            open(self.loaded, "w").close()
        env = {k: v for k, v in os.environ.items() if not k.startswith("TG_AGENT_")}
        env.update(PATH=self.fakebin + os.pathsep + os.environ.get("PATH", ""),
                   HOME=self.home, STUB_STATE=self.state, FAKE_LOG=self.log,
                   FAKE_UNAME=uname, FAKE_ACTIVE="1" if active else "0",
                   FAKE_LOADED=self.loaded, KICKAGENTS_APP="1" if app else "0",
                   FAKE_NO_USER_BUS="0" if user_bus else "1")
        r = subprocess.run(["bash", os.path.join(self.app, "install.sh")] + list(args),
                           input=stdin, capture_output=True, text=True, env=env, timeout=60)
        with open(self.state) as f:
            state = json.load(f)
        calls = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                calls = f.read().splitlines()
        return r, state, calls

    # --- token check ---------------------------------------------------------------

    def test_network_failure_on_saved_token_retries_same_token(self):
        r, state, _ = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       codes=[3, 0], stdin="\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Could not reach Telegram (network problem: timed out)", r.stdout)
        self.assertNotIn("did not accept", r.stdout)
        self.assertNotIn("Paste the bot token", r.stdout)
        self.assertIn("Using your bot @my_bot", r.stdout)
        self.assertEqual(state["checked"], [TOKEN, TOKEN])
        self.assertNotIn(TOKEN, r.stdout + r.stderr)

    def test_network_failure_on_new_token_keeps_it_for_retry(self):
        r, state, _ = self.run_install({"TG_ALLOWED_USER_IDS": "7"}, codes=[3, 3, 0],
                                       stdin=TOKEN + "\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("Could not reach Telegram"), 2)
        self.assertEqual(r.stdout.count("Paste the bot token"), 1)
        self.assertEqual(state["checked"], [TOKEN] * 3)
        self.assertEqual(state["env"]["TG_BOT_TOKEN"], TOKEN)
        self.assertNotIn(TOKEN, r.stdout + r.stderr)

    def test_network_failure_without_input_exits_cleanly(self):
        r, state, _ = self.run_install({"TG_BOT_TOKEN": TOKEN}, codes=[3], stdin="")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(state["env"]["TG_BOT_TOKEN"], TOKEN)     # kept, not replaced
        self.assertNotIn("did not accept", r.stdout)
        self.assertNotIn("Starting the bot", r.stdout)

    def test_rejected_token_asks_for_a_new_one(self):
        r, state, _ = self.run_install({"TG_ALLOWED_USER_IDS": "7"}, codes=[1, 0],
                                       stdin="bad\n" + TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Telegram did not accept this token", r.stdout)
        self.assertNotIn("Could not reach Telegram", r.stdout)
        self.assertEqual(state["checked"], ["bad", TOKEN])
        self.assertEqual(state["env"]["TG_BOT_TOKEN"], TOKEN)

    def test_rejected_saved_token_is_replaced(self):
        r, state, _ = self.run_install({"TG_BOT_TOKEN": "old", "TG_ALLOWED_USER_IDS": "7"},
                                       codes=[1, 0], stdin=TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rejected the token in secrets.env", r.stdout)
        self.assertEqual(state["env"]["TG_BOT_TOKEN"], TOKEN)

    # --- Linux: systemd --------------------------------------------------------------

    def test_systemd_fresh_install_starts_once(self):
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--user enable --now kickagents.service", calls)
        self.assertFalse([c for c in calls if " restart " in f" {c} "])
        unit = os.path.join(self.home, ".config", "systemd", "user", "kickagents.service")
        self.assertTrue(os.path.isfile(unit))

    def test_systemd_unit_finds_agent_clis_and_stops_cleanly(self):
        r, _, _ = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        unit = os.path.join(self.home, ".config", "systemd", "user", "kickagents.service")
        with open(unit) as f:
            text = f.read()
        path_line = [l for l in text.splitlines() if l.startswith('Environment="PATH=')]
        self.assertEqual(len(path_line), 1, text)
        dirs = path_line[0][len('Environment="PATH='):-1].split(":")
        # the systemd user PATH lacks ~/.local/bin, where `claude` and `cursor-agent` live
        self.assertEqual(dirs[0], os.path.join(self.home, ".local", "bin"))
        self.assertIn(self.fakebin, dirs)
        self.assertIn("SuccessExitStatus=143", text)
        # crashguard: no restart on 76/77/78, every exit reported, comments written as is
        # (a backquote in the heredoc once ran a command at install time)
        self.assertIn("RestartPreventExitStatus=76 77 78", text)
        self.assertIn("after-exit", text)
        self.assertIn('# "service": the bot itself is the main process', text)
        watcher = os.path.join(self.home, ".config", "systemd", "user", "kickagents-config.path")
        with open(watcher) as f:
            self.assertIn("PathModified=", f.read())
        # Restart=on-failure brings it back after exit 75: Pro's "Restart now" may offer it
        self.assertIn('Environment="KICKAGENTS_SUPERVISOR=restart"', text)
        self.assertIn("Restart=on-failure", text)
        # stop/restart end only the bot (the main process): working agents keep running
        self.assertIn("\nKillMode=process\n", text)

    def test_systemd_reinstall_restarts_running_service(self):
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       active=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--user restart kickagents.service", calls)
        self.assertIn("--user enable kickagents.service", calls)
        self.assertNotIn("--user enable --now kickagents.service", calls)
        self.assertLess(calls.index("--user daemon-reload"),
                        calls.index("--user restart kickagents.service"))
        self.assertIn("Restarted the systemd user service", r.stdout)

    def read_unit(self):
        unit = os.path.join(self.home, ".config", "systemd", "user", "kickagents.service")
        with open(unit) as f:
            lines = f.read().splitlines()
        return {l.split("=", 1)[0]: l.split("=", 1)[1] for l in lines if "=" in l}

    def test_systemd_unit_paths(self):
        r, _, _ = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        unit = self.read_unit()
        app = os.path.realpath(self.app)
        self.assertEqual(unit["WorkingDirectory"].replace("%%", "%"), app)
        self.assertEqual(systemd_exec_argv(unit["ExecStart"]),
                         ["/bin/bash", app + "/start.sh", "service"])

    def test_no_user_systemd_falls_back_to_start_sh(self):
        # containers and WSL: systemctl is there, but no user manager answers
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       user_bus=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["--user show-environment"])
        self.assertIn("./start.sh daemon", r.stdout)
        self.assertFalse(os.path.exists(
            os.path.join(self.home, ".config", "systemd", "user", "kickagents.service")))

    # --- macOS: launchd --------------------------------------------------------------

    def _launchctl(self, calls):
        return [c.split()[0] + (" -k" if " -k " in f" {c} " else "")
                for c in calls if not c.startswith("print") and ".config" not in c]

    def test_launchd_fresh_install_starts_once(self):
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       uname="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._launchctl(calls), ["bootstrap", "kickstart"])
        self.assertIn("Running in the background", r.stdout)

    def test_launchd_reinstall_reloads_loaded_agent(self):
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       uname="Darwin", loaded=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._launchctl(calls), ["bootout", "bootstrap", "kickstart"])
        self.assertIn("Restarted with the current code", r.stdout)

    def test_install_works_without_a_USER_variable(self):
        # containers, cron and some service managers do not set USER
        saved = os.environ.pop("USER", None)
        try:
            r, _, _ = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"})
        finally:
            if saved is not None:
                os.environ["USER"] = saved
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("enable-linger", r.stdout)

    def test_macos_app_is_built_before_the_service_starts(self):
        _exe(os.path.join(self.fakebin, "swiftc"), "#!/bin/sh\nexit 0\n")
        built = os.path.join(self.home, "Applications", "kickagents.app")
        _exe(os.path.join(self.app, "bin", "build-macos-app.sh"),
             f'#!/bin/sh\necho "build" >> "$FAKE_LOG"\nmkdir -p "{built}"\necho "{built}"\n')
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       uname="Darwin", app=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"App: {built}", r.stdout)
        self.assertLess(calls.index("build"), next(i for i, c in enumerate(calls)
                                                   if c.startswith("bootstrap")))

    def test_a_failed_app_build_never_fails_the_install(self):
        _exe(os.path.join(self.fakebin, "swiftc"), "#!/bin/sh\nexit 0\n")
        _exe(os.path.join(self.app, "bin", "build-macos-app.sh"), "#!/bin/sh\nexit 1\n")
        r, _, _ = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                   uname="Darwin", app=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Could not build the kickagents app", r.stdout)
        self.assertIn("Running in the background", r.stdout)

    def test_launchd_never_asks_systemd(self):
        r, _, calls = self.run_install({"TG_BOT_TOKEN": TOKEN, "TG_ALLOWED_USER_IDS": "7"},
                                       uname="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse([c for c in calls if c.startswith("--user")], calls)


class InstallScriptOddPathTests(InstallScriptTests):
    """The same install from a folder whose name systemd would misread unescaped: spaces,
    its `%` specifiers, `$` variables, quotes and a backslash."""
    APP_NAME = 'my kick agents 100% $HOME "q" \\x'

    def test_systemd_unit_paths(self):
        super().test_systemd_unit_paths()
        unit = self.read_unit()
        self.assertIn(" 100%% $HOME ", unit["WorkingDirectory"])
        self.assertIn(' 100%% $$HOME \\"q\\" \\\\x/start.sh" service', unit["ExecStart"])


class WindowsInstallerTextTests(unittest.TestCase):
    """install.ps1 cannot run here; these check what a fresh Windows needs from it."""

    def setUp(self):
        with open(os.path.join(ROOT, "install.ps1"), encoding="utf-8") as f:
            self.text = f.read()

    def test_windows_fetches_root_certificates_before_python_calls_telegram(self):
        # Python only reads the Windows certificate store; a fresh machine lacks the root
        # behind api.telegram.org until a Windows request downloads it
        warm = self.text.index("\nGet-Roots\n")
        first_check = self.text.index("Check-Token $current")
        self.assertLess(warm, first_check)
        self.assertIn("https://api.telegram.org", self.text[:warm])

    def test_cursor_is_looked_for_where_the_bot_runs_it(self):
        # N9: the bot's default Cursor path on Windows must pass the installer's check too
        sys.path.insert(0, ROOT)
        from agentbot import config
        with mock.patch.object(config.os, "name", "nt"):
            bot = config.default_cursor_bin({"LOCALAPPDATA": "LAD"})
        rel = bot.replace("/", "\\")[len("LAD\\"):]
        self.assertEqual(rel, "cursor-agent\\cursor-agent.cmd")
        self.assertIn(f'Join-Path $env:LOCALAPPDATA "{rel}"', self.text)
        self.assertIn('Check-Agent "Cursor" "cursor-agent" "https://cursor.com/cli" @($cursorCmd)',
                      self.text)


class WindowsPrintedCommandsTests(unittest.TestCase):
    """N5: a new PowerShell window opens in the home folder with the Restricted policy, so
    every command the scripts print runs start.ps1 / install.ps1 by full path, Bypass."""

    def test_no_relative_script_commands_are_printed(self):
        for name in ("install.ps1", "start.ps1"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIn('$StartCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File '
                          '`"$Root\\start.ps1`""', text)
            for line in text.splitlines():
                if line.lstrip().startswith("#"):
                    continue                      # the usage header
                self.assertNotRegex(line, r"\.\\(start|install)\.ps1", f"{name}: {line}")
            self.assertIn("$StartCmd", text.split("$StartCmd = ", 1)[1])


if __name__ == "__main__":
    unittest.main()
