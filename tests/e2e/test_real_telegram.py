"""Real-Telegram E2E: the real bot process, real Telegram (test environment), a real user
account tapping real buttons. Opt-in (KICKAGENTS_E2E=1), see README.md. Agents are fake.

Scenarios: pairing by deep link, the home panel and project choice by buttons, a task with
the progress card and the final answer as its own message, Approve/Deny of a permission
request, Stop on a running task, a stale button after a restart.
"""

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CONFIG = os.path.expanduser("~/.kickagents-e2e/config.json")
ENABLED = os.environ.get("KICKAGENTS_E2E") == "1" and os.path.exists(CONFIG)

try:                                     # dev-only driver; the suite never needs it
    from telethon.errors import FloodWaitError
    sys.path.insert(0, HERE)
    from setup_env import test_client
except ImportError:
    ENABLED = False

ACTION_GAP = 1.2                         # seconds between user actions (rate limits)


@unittest.skipUnless(ENABLED, "real-Telegram E2E is opt-in: KICKAGENTS_E2E=1 + setup_env.py")
class RealTelegram(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CONFIG) as f:
            cls.conf = json.load(f)
        cls.client = test_client(cls.conf["api_id"], cls.conf["api_hash"],
                                 cls.conf["session"], cls.conf["dc"])
        cls.client.connect()
        cls.bot = cls.conf["bot_username"]
        cls.tmp = tempfile.mkdtemp(prefix="kick-e2e-")
        cls.project = os.path.join(cls.tmp, "home", "projects", "demo")
        os.makedirs(cls.project)
        subprocess.run(["git", "init", "-q", cls.project])
        cls.agents = os.path.join(cls.tmp, "agents")
        os.makedirs(cls.agents)
        with open(os.path.join(ROOT, "tests", "integration", "fake_agent.py")) as f:
            fake = f.read()
        for name in ("claude", "codex", "cursor-agent"):
            path = os.path.join(cls.agents, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable}\n" + fake)
            os.chmod(path, 0o755)
        cls.code = "e2e" + secrets.token_hex(6)
        cls.proc = None
        cls.start_bot()

    @classmethod
    def start_bot(cls):
        env = {"HOME": os.path.join(cls.tmp, "home"), "PATH": cls.agents + ":/usr/bin:/bin",
               "TG_BOT_TOKEN": cls.conf["bot_token"], "TG_AGENT_API_TEST": "1",
               "TG_AGENT_SETUP_CODE": cls.code, "TG_AGENT_SECRETS_FILE": os.path.join(cls.tmp, "secrets.env"),
               "TG_AGENT_LOG": os.path.join(cls.tmp, "audit.log"),
               "TG_AGENT_CLAUDE_BIN": os.path.join(cls.agents, "claude"),
               "TG_AGENT_CODEX_BIN": os.path.join(cls.agents, "codex"),
               "TG_AGENT_CURSOR_BIN": os.path.join(cls.agents, "cursor-agent"),
               "KICKAGENTS_PRO_PATH": os.path.join(cls.tmp, "no-pro"),
               "KICKAGENTS_LICENSE_SERVER": "", "PYTHONUNBUFFERED": "1", "LANG": "en_US.UTF-8"}
        cls.out = open(os.path.join(cls.tmp, "bot.out"), "ab")
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bin", "bot.py")],
                                    env=env, cwd=cls.tmp, stdout=cls.out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        time.sleep(3)

    @classmethod
    def stop_bot(cls):
        if cls.proc and cls.proc.poll() is None:
            os.killpg(cls.proc.pid, signal.SIGTERM)
            cls.proc.wait(10)
        cls.out.close()

    @classmethod
    def tearDownClass(cls):
        cls.stop_bot()
        cls.client.disconnect()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- user actions, rate-limit safe --
    def act(self, fn, *args, **kw):
        while True:
            try:
                result = fn(*args, **kw)
                time.sleep(ACTION_GAP)
                return result
            except FloodWaitError as e:              # Telegram says how long to wait
                time.sleep(e.seconds + 1)

    def say(self, text):
        return self.act(self.client.send_message, self.bot, text)

    def wait_message(self, needle, timeout=30, after_id=0):
        """Newest bot message containing needle (edits included), polled with a deadline."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for m in self.client.get_messages(self.bot, limit=15):
                if m.id > after_id and not m.out and needle in (m.raw_text or ""):
                    return m
            time.sleep(1.0)
        recent = [(m.id, (m.raw_text or "")[:80]) for m in self.client.get_messages(self.bot, limit=8)]
        self.fail(f"no bot message with {needle!r} within {timeout}s; recent: {recent}")

    def tap(self, message, data_prefix):
        for row in (message.buttons or []):
            for b in row:
                data = getattr(b, "data", b"") or b""
                if data.decode("utf-8", "replace").startswith(data_prefix):
                    return self.act(b.click)
        self.fail(f"no button {data_prefix!r} on message {message.id}")

    # -- scenarios, in order: each builds on the previous one --
    def test_1_pairing_by_deep_link(self):
        self.say(f"/start {self.code}")
        self.wait_message("Paired")
        agent_msg = self.wait_message("Which agent")
        self.tap(agent_msg, "wz:agent:claude")
        folders = self.wait_message("Which folders")
        self.tap(folders, "wz:prj:")
        self.tap(self.wait_message("Which folders"), "wz:done")
        self.tap(self.wait_message("3/4"), "wz:perm:ask")
        self.tap(self.wait_message("4/4"), "wz:nav:off")
        self.wait_message("Send your first task now")

    def test_2_task_progress_card_and_answer(self):
        nonce = secrets.token_hex(4)
        sent = self.say(f"[[scenario:tool]] check {nonce}")
        card = self.wait_message("✅ Done in", after_id=sent.id)
        self.assertIn("example.py", card.raw_text)
        self.assertFalse(card.buttons)                       # Stop is gone after the run
        self.wait_message("The file looks fine.", after_id=sent.id)

    def test_3_home_panel_by_buttons(self):
        sent = self.say("/menu")
        panel = self.wait_message("🏠 kickagents", after_id=sent.id)
        self.tap(panel, "h:prj")
        projects = self.wait_message("Choose a project", after_id=sent.id)
        self.assertEqual(projects.id, panel.id)              # edited in place, not a new message
        self.tap(projects, "h:home")
        self.wait_message("🏠 kickagents", after_id=sent.id)

    def test_4_permission_allow_from_the_phone(self):
        sent = self.say("[[scenario:perm]] push it")
        card = self.wait_message("🔐 Claude wants to use Bash", after_id=sent.id)
        self.tap(card, "ap:")
        self.wait_message("ran: git push origin main", after_id=sent.id)

    def test_5_stop_button_stops_the_task(self):
        sent = self.say("[[scenario:slow]] wait")
        card = self.wait_message("⏳", after_id=sent.id)
        self.tap(card, "r:stop:")
        self.wait_message("🛑 Stopped in", after_id=sent.id)

    def test_6_stale_button_after_restart_redraws(self):
        sent = self.say("/project")
        menu = self.wait_message("Choose a project", after_id=sent.id)
        type(self).stop_bot()
        type(self).start_bot()
        self.tap(menu, "h:p:")                              # pressed after the restart
        self.wait_message("🏠 kickagents", after_id=sent.id)


if __name__ == "__main__":
    unittest.main()
