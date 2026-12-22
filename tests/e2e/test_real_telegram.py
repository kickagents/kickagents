"""Real-Telegram E2E: the real bot process, real Telegram (test environment), a real user
account tapping real buttons. Opt-in (KICKAGENTS_E2E=1), see README.md. Agents are fake.

Scenarios: pairing by deep link and the setup wizard, a task with the progress card and the
final answer as its own message, the home panel and project choice by buttons, Allow of a
permission request, Stop on a running task, a secret masked on the way out, a button sent
before a restart still working after it (with what setup saved, as start.sh restarts it).

The same journeys run against the local fake Bot API in tests/integration/test_it_journeys.py
on every run; this tier only adds what a fake cannot show (real rendering, edits, buttons,
rate limits). Keep the expected texts in step with that module.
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
        # like start.sh: what setup saved (owner, projects, agent) wins over the first-run
        # values, so a restart keeps the pairing instead of asking for the code again
        sys.path.insert(0, ROOT)
        from agentbot import envfile
        saved = envfile.read(env["TG_AGENT_SECRETS_FILE"])
        if "TG_ALLOWED_USER_IDS" in saved:
            env.pop("TG_AGENT_SETUP_CODE", None)
        env.update(saved)
        out_path = os.path.join(cls.tmp, "bot.out")
        cls.out = open(out_path, "ab")
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bin", "bot.py")],
                                    env=env, cwd=cls.tmp, stdout=cls.out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 30                # an event with a deadline, not a sleep
        while time.monotonic() < deadline:
            with open(out_path, encoding="utf-8", errors="replace") as f:
                if "bot started" in f.read():
                    return
            if cls.proc.poll() is not None:
                break
            time.sleep(0.2)
        with open(out_path, encoding="utf-8", errors="replace") as f:
            raise AssertionError("bot did not start:\n" + f.read()[-3000:])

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

    def wait_button(self, data_prefix, timeout=30, after_id=0):
        """Newest bot message that carries an inline button with this data prefix."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for m in self.client.get_messages(self.bot, limit=15):
                if m.id > after_id and not m.out and any(
                        (getattr(b, "data", b"") or b"").decode("utf-8", "replace")
                        .startswith(data_prefix) for row in (m.buttons or []) for b in row):
                    return m
            time.sleep(1.0)
        self.fail(f"no button {data_prefix!r} within {timeout}s")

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
        answer = self.wait_message("The file looks fine.", after_id=sent.id)
        step = self.wait_message("example.py", after_id=sent.id)
        self.assertLess(step.id, answer.id)                  # the step, then the answer
        self.assertFalse(step.buttons)                       # a closed record: no Stop left
        self.assertNotIn("**", answer.raw_text)              # markdown rendered, not raw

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
        card = self.wait_button("r:stop:", after_id=sent.id)      # the live card
        self.tap(card, "r:stop:")
        self.wait_message("Stopped after", after_id=sent.id)

    def test_5b_secret_is_masked_on_the_way_out(self):
        sent = self.say("[[scenario:secret]] show me")
        answer = self.wait_message("keep it safe", after_id=sent.id)
        self.assertNotIn("sk-ant-api03-AAAA", answer.raw_text)

    def test_6_stale_button_after_restart_redraws(self):
        sent = self.say("/project")
        menu = self.wait_message("Choose a project", after_id=sent.id)
        type(self).stop_bot()
        type(self).start_bot()
        self.tap(menu, "h:p:")                              # pressed after the restart
        self.wait_message("🏠 kickagents", after_id=sent.id)


if __name__ == "__main__":
    unittest.main()
