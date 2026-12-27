"""Runs the real bot (bin/bot.py) as a subprocess against FakeTelegram and fake agent CLIs.

Isolation: a temp HOME (state, uploads, ~/.codex never touch the real ones), a temp
project, fake `claude` / `codex` / `cursor-agent` executables, Pro switched off, no
license server. Each test talks as its own Telegram user, so tests in one class share a
bot process without sharing chat state.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from .fake_telegram import FakeTelegram

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.dirname(os.path.abspath(__file__))
IS_WINDOWS = os.name == "nt"
# Windows has no shebangs: the fake CLIs are .py files, which the bot runs with Python
# (oscompat.resolve_argv)
EXT = ".py" if IS_WINDOWS else ""
USERS = list(range(1001, 1061))         # allowed Telegram user ids, one per test
TOKEN = "123:TEST"


class BotProcess:
    def __init__(self, extra_env=None, allowed=USERS, projects=True, agent_bins=None):
        """agent_bins: {"claude": path, ...} to run real CLIs (live tier) with the real HOME
        so their logins work; default: fake CLIs and an isolated HOME."""
        self.tmp = tempfile.mkdtemp(prefix="kickagents-it-")
        self.home = os.path.join(self.tmp, "home")
        self.project = os.path.join(self.home, "proj")
        self.bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.project)
        os.makedirs(self.bindir)
        with open(os.path.join(self.project, "notes.md"), "w", encoding="utf-8") as f:
            f.write("# notes\nexisting file\n")
        with open(os.path.join(HERE, "fake_agent.py"), encoding="utf-8") as f:
            src = f.read()
        for name in ("claude", "codex", "cursor-agent"):
            path = os.path.join(self.bindir, name + EXT)
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"#!{sys.executable}\n" + src)
            os.chmod(path, 0o755)
        self.agent_log = os.path.join(self.tmp, "agent-calls.jsonl")
        self.tg = FakeTelegram(TOKEN).start()
        self.env = {
            "HOME": self.home,
            "PATH": self.bindir + os.pathsep + os.environ.get("PATH", ""),
            "TG_BOT_TOKEN": TOKEN,
            "TG_ALLOWED_USER_IDS": ",".join(str(u) for u in allowed),
            "TG_AGENT_API_BASE": self.tg.base,
            "TG_AGENT_CLAUDE_BIN": os.path.join(self.bindir, "claude" + EXT),
            "TG_AGENT_CODEX_BIN": os.path.join(self.bindir, "codex" + EXT),
            "TG_AGENT_CURSOR_BIN": os.path.join(self.bindir, "cursor-agent" + EXT),
            "TG_AGENT_LOG": os.path.join(self.tmp, "audit.log"),
            "TG_AGENT_SECRETS_FILE": os.path.join(self.tmp, "secrets.env"),
            "TG_AGENT_STREAM_FLUSH_SEC": "0.2",
            "KICKAGENTS_PRO_PATH": os.path.join(self.tmp, "no-pro"),
            "KICKAGENTS_LICENSE_SERVER": "",
            "KICKAGENTS_LICENSE_FILE": os.path.join(self.tmp, "license.key"),
            "FAKE_AGENT_LOG": self.agent_log,
            "PYTHONUNBUFFERED": "1",
            "PYTHONFAULTHANDLER": "1",           # SIGABRT on a failed test dumps every thread
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        if IS_WINDOWS:
            # Python cannot even start without SYSTEMROOT (random numbers, sockets);
            # the home folder there is USERPROFILE, HOME is not read
            self.env.update({k: os.environ[k] for k in (
                "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
                if k in os.environ})
            self.env.update({"USERPROFILE": self.home, "PYTHONUTF8": "1",
                             "APPDATA": os.path.join(self.home, "AppData", "Roaming"),
                             "LOCALAPPDATA": os.path.join(self.home, "AppData", "Local")})
        # coverage.py measures child processes through its env vars (dev-only, see [tool.coverage] in pyproject.toml)
        self.env.update({k: v for k, v in os.environ.items() if k.startswith("COVERAGE_")})
        if agent_bins:
            # real CLIs need the user's login (Keychain looks up USER/LOGNAME etc.): inherit
            # the environment, minus variables of an enclosing agent session
            inherited = {k: v for k, v in os.environ.items()
                         if not k.startswith(("CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT"))}
            self.env = {**inherited, **self.env, "HOME": os.path.expanduser("~")}
            for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA"):
                if k in os.environ:
                    self.env[k] = os.environ[k]
            for name, path in agent_bins.items():
                key = {"claude": "TG_AGENT_CLAUDE_BIN", "codex": "TG_AGENT_CODEX_BIN",
                       "cursor": "TG_AGENT_CURSOR_BIN"}[name]
                self.env[key] = path
        if projects:
            self.env["TG_AGENT_PROJECTS"] = f"proj={self.project}"
        self.env.update(extra_env or {})
        self.proc = None
        self.out_path = os.path.join(self.tmp, "bot.out")
        # the command that starts the bot; suites of add-ons replace it with a launcher
        self.argv = [sys.executable, os.path.join(ROOT, "bin", "bot.py")]

    def start(self):
        self.out = open(self.out_path, "ab")
        self.proc = subprocess.Popen(self.argv,
                                     env=self.env, cwd=self.tmp, stdout=self.out,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError("bot exited at startup:\n" + self.output())
            if "bot started" in self.output():
                return self
            time.sleep(0.05)
        raise AssertionError("bot did not start:\n" + self.output())

    def stop(self, agents=False):
        """End the bot. Its agents outlive it, as after a real crash or restart (macOS and
        Linux: their own session; Windows: no kill-on-close job). `agents`: on Windows end
        them too (taskkill /T, like `start.ps1 stop`)."""
        if self.proc and self.proc.poll() is None and IS_WINDOWS:
            if agents:
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True, timeout=15)
            if self.proc.poll() is None:
                self.proc.terminate()
            self.proc.wait(10)
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(5)
        if getattr(self, "out", None):
            self.out.close()

    def restart(self):
        self.stop()
        return self.start()

    def crash(self):
        """End the bot the hard way (SIGKILL on macOS/Linux, TerminateProcess on Windows):
        no shutdown code runs, as after a power cut or an out-of-memory kill. Its agents
        keep running, as in `stop`."""
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if getattr(self, "out", None):
            self.out.close()

    def load_secrets(self):
        """Read secrets.env into the bot's environment the way start.sh, launchd, systemd
        and the Windows task do before they start the bot: what setup saved there (owner,
        projects, agent) is what a real restart sees."""
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        from agentbot import envfile
        saved = envfile.read(self.env["TG_AGENT_SECRETS_FILE"])
        self.env.update(saved)
        for name in ("TG_ALLOWED_USER_IDS", "TG_AGENT_SETUP_CODE"):
            if name not in saved and not self.env.get(name):
                self.env.pop(name, None)        # unset, not empty, like a real install
        return saved

    def close(self):
        self.stop(agents=True)
        self.tg.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def output(self):
        try:
            with open(self.out_path, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def agent_calls(self):
        try:
            with open(self.agent_log, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []


class BotTestCase(unittest.TestCase):
    """One bot per class; every test gets a fresh Telegram user (= fresh chat)."""
    EXTRA_ENV: dict = {}
    PROJECTS = True
    _ids = None

    @classmethod
    def prepare(cls, bot):
        """Change bot.env (a proxy, a gate file) before the bot starts."""

    @classmethod
    def setUpClass(cls):
        cls.bot = BotProcess(cls.EXTRA_ENV, projects=cls.PROJECTS)
        try:
            cls.prepare(cls.bot)
            cls.bot.start()
        except BaseException:
            cls.bot.close()
            raise
        cls.tg = cls.bot.tg
        cls._ids = itertools.count()

    @classmethod
    def tearDownClass(cls):
        cls.bot.close()

    def setUp(self):
        self.uid = USERS[next(self._ids)]
        self._violations0 = len(self.tg.violations)
        self._callbacks0 = len(self.tg.pushed_callbacks)

    def assert_bot_api_contract(self, settle=3.0):
        """Every Bot API call fit the official spec, and every pressed button got exactly
        one answerCallbackQuery (otherwise the user's button spins)."""
        new = self.tg.violations[self._violations0:]
        self.assertEqual(new, [], "Bot API contract violations")
        pressed = self.tg.pushed_callbacks[self._callbacks0:]
        deadline = time.monotonic() + settle
        while time.monotonic() < deadline and any(self.tg.answered.get(q, 0) < 1 for q in pressed):
            time.sleep(0.05)
        counts = {q: self.tg.answered.get(q, 0) for q in pressed}
        self.assertEqual([q for q, n in counts.items() if n != 1], [],
                         f"callbacks not answered exactly once: {counts}")

    def tearDown(self):
        if getattr(self._outcome, "success", True) and not any(
                e is not None for _, e in getattr(self._outcome, "errors", []) or []):
            self.assert_bot_api_contract()
        if any(e is not None for _, e in getattr(self._outcome, "errors", []) or []) or \
                not getattr(self._outcome, "success", True):
            if os.environ.get("IT_DUMP_STACKS") and self.bot.proc.poll() is None:
                os.kill(self.bot.proc.pid, signal.SIGABRT)
                time.sleep(1)
            print("\n--- bot output ---\n" + self.bot.output()[-6000:], file=sys.stderr)
            print(f"--- queue: next_update_id={self.tg.next_update_id} pending={self.tg.updates}", file=sys.stderr)
            tail = [(c["method"], str(c["params"].get("chat_id", "") or c["params"].get("offset", "")),
                     str(c["params"].get("text", ""))[:60]) for c in self.tg.calls[-15:]]
            print("--- last Bot API calls ---\n" + "\n".join(map(str, tail)), file=sys.stderr)

    # -- talking to the bot --
    def say(self, text, uid=None):
        self.tg.push_text(uid or self.uid, text)

    def expect(self, needle, timeout=10.0, uid=None):
        return self.tg.wait_text(uid or self.uid, needle, timeout)

    def text(self, uid=None):
        return self.tg.chat_text(uid or self.uid)

    def click(self, data_prefix, uid=None, timeout=10.0):
        uid = uid or self.uid
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(uid, data_prefix), timeout,
                                     f"button {data_prefix!r} in chat {uid}:\n{self.text(uid)}")
        self.tg.push_callback(uid, data, mid)

    def activate(self, agent="claude"):
        """/claude (etc.) -> the home panel -> 🆕 New session -> agent active."""
        self.say(f"/{agent}")
        self.expect("🤖 Agent:")
        self.click("h:new")
        self.expect("New session")

    def ask(self, prompt, done, timeout=15.0):
        """Send a prompt, wait until the bot has finished the request (its audit line is
        written after the session is saved), then check that `done` is in the chat."""
        before = self.finished_prompts()
        self.say(prompt)
        self.tg.wait_for(lambda: self.finished_prompts() > before, timeout,
                         lambda: f"request {prompt!r} to finish; chat:\n{self.text()}")
        return self.expect(done, 5)

    def finished_prompts(self):
        """How many requests of this test's user the bot has finished (audit log)."""
        try:
            with open(self.bot.env["TG_AGENT_LOG"], encoding="utf-8") as f:
                rows = [json.loads(line) for line in f if line.strip()]
        except (OSError, ValueError):
            return 0
        return sum(1 for r in rows if r.get("event") == "prompt" and r.get("user_id") == self.uid)

    def calls(self, uid_prompt_part=None):
        calls = self.bot.agent_calls()
        if uid_prompt_part:
            calls = [c for c in calls if uid_prompt_part in (c.get("prompt") or "")]
        return calls
