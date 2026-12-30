"""User journeys end to end: the real bot process, a fake Bot API and fake agent CLIs.

The other integration modules check one behaviour each. These follow one user through a
whole story in one chat, so a state that one step leaves behind (pairing saved, a session,
a pending approval, a stopped run, a crash) is what the next step really starts from:

- FirstRunJourney: install -> pair with the code -> setup wizard -> first task -> restart
  with what setup saved -> the same owner, project and session.
- DailyWorkJourney: tool use, an approval, a generated file, a masked secret, Stop, and the
  chat is free again afterwards.
- SecretFileJourney: new files with credentials go out masked or as a note; the real file
  only on a tap.
- CrashRecoveryJourney: the bot is killed mid-run (SIGKILL), comes back, tells the owner,
  removes the dead Stop button and leaves the agent alone; old menu buttons still work.

After each journey its logs and state files are scanned (CORE-E2E-34): the bot token, the
pairing code, a license key and the secrets the agent printed never land there.

No network, no tokens. See tests/e2e/README.md for how these fit with the other tiers.
"""

import os
import time
import unittest

from .harness import IS_WINDOWS, TOKEN, BotProcess, BotTestCase

OWNER = 3001
STRANGER = 3999
CODE = "pair-journey-0042"
LICENSE = "KA1-LICENSE-NEVER-LOGGED-7731"
FAKE_SECRET = "sk-ant-api03-" + "A" * 40          # what fake_agent's `secret` scenario prints


def assert_clean_logs(test, bot, extra=()):
    """CORE-E2E-34: no secret in anything the bot wrote: its output (what launchd, systemd
    and the Windows task keep as the log), the audit log and the state files. secrets.env
    is where the token belongs; the project and the fake CLIs are not the bot's files.
    The pairing link printed at startup while nobody is paired is the one allowed place
    for the pairing code."""
    needles = [TOKEN, CODE, LICENSE, FAKE_SECRET, "hunter2-fake-secret", *extra]
    skip = {os.path.realpath(p) for p in (bot.env["TG_AGENT_SECRETS_FILE"],
                                          bot.env["KICKAGENTS_LICENSE_FILE"], bot.agent_log)}
    found = []
    for folder, dirs, files in os.walk(bot.tmp):
        dirs[:] = [d for d in dirs if os.path.realpath(os.path.join(folder, d)) not in
                   (os.path.realpath(bot.bindir), os.path.realpath(bot.project))]
        for name in files:
            path = os.path.join(folder, name)
            if os.path.realpath(path) in skip:
                continue
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            # the one allowed place for the code: the pairing link printed while nobody is
            # paired yet (the owner may read it from the service log)
            text = "\n".join(line for line in text.splitlines()
                             if not line.startswith("[setup] Pair your Telegram account: "))
            found += [f"{os.path.relpath(path, bot.tmp)}: {n!r}" for n in needles if n in text]
    test.assertEqual(found, [], "secrets in the bot's logs or state files")


def _alive(pid):
    if IS_WINDOWS:
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _end(pid):
    if not _alive(pid):
        return
    if IS_WINDOWS:
        import subprocess
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


class FirstRunJourney(unittest.TestCase):
    """A fresh install: no owner, no projects, only the pairing code the installer printed."""

    def setUp(self):
        self.bot = BotProcess({"TG_AGENT_SETUP_CODE": CODE}, allowed=[], projects=False)
        self.addCleanup(self.bot.close)
        self.bot.start()
        self.tg = self.bot.tg

    def click(self, uid, prefix, timeout=10.0):
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(uid, prefix), timeout,
                                     lambda: f"button {prefix!r}; chat:\n{self.tg.chat_text(uid)}")
        self.tg.push_callback(uid, data, mid)

    def ticked(self, uid, name):
        """True when the project picker shows `name` selected (a ☑️ button)."""
        return any(b.get("callback_data", "").startswith("wz:prj:") and
                   b.get("text", "").startswith("☑️ " + name + " ")
                   for m in self.tg.chat_messages(uid)
                   for row in (m.get("markup") or {}).get("inline_keyboard", []) for b in row)

    def finished(self, uid):
        import json
        try:
            with open(self.bot.env["TG_AGENT_LOG"], encoding="utf-8") as f:
                rows = [json.loads(line) for line in f if line.strip()]
        except (OSError, ValueError):
            return 0
        return sum(1 for r in rows if r.get("event") == "prompt" and r.get("user_id") == uid)

    def test_install_pair_setup_first_task_and_restart(self):
        tg = self.tg
        # 1. pairing: the deep link of the installer is "/start <code>"
        tg.push_text(OWNER, f"/start {CODE}")
        tg.wait_text(OWNER, "✅ Paired")
        # 2. the wizard opens by itself: agent, projects, permissions, folders
        tg.wait_text(OWNER, "1/4")
        self.click(OWNER, "wz:agent:claude")
        tg.wait_text(OWNER, "2/4")
        tg.push_text(OWNER, self.bot.project)              # a typed path selects it
        tg.wait_for(lambda: self.ticked(OWNER, "proj"), 10,
                    lambda: "the typed project ticked; chat:\n" + tg.chat_text(OWNER))
        self.click(OWNER, "wz:done")
        tg.wait_text(OWNER, "3/4")
        self.click(OWNER, "wz:perm:ask")
        tg.wait_text(OWNER, "4/4")
        self.click(OWNER, "wz:nav:off")
        tg.wait_text(OWNER, "🎉 Setup done.")
        self.assertIn("Permissions: 🛡 ask me", tg.chat_text(OWNER))
        self.assertIn("Folders: 📁 only my projects", tg.chat_text(OWNER))
        # 3. the first task runs at once in the chosen project
        tg.push_text(OWNER, "j-first task")
        tg.wait_text(OWNER, "echo: j-first task", timeout=15)
        first = [c for c in self.bot.agent_calls() if "j-first" in (c.get("prompt") or "")][-1]
        self.assertEqual(first["agent"], "claude")
        self.assertEqual(os.path.realpath(first["cwd"]), os.path.realpath(self.bot.project))
        tg.wait_for(lambda: self.finished(OWNER) >= 1, 10, "the first turn to be saved")
        # 4. everything setup decided is in secrets.env, never the one-time code
        saved = self.bot.load_secrets()
        self.assertEqual(saved.get("TG_ALLOWED_USER_IDS"), str(OWNER))
        self.assertEqual(saved.get("TG_AGENT_DEFAULT_AGENT"), "claude")
        self.assertIn(os.path.realpath(self.bot.project), saved.get("TG_AGENT_PROJECTS", ""))
        self.assertNotIn("TG_AGENT_SETUP_CODE", saved)
        # 5. a restart reads it back: same owner, no wizard, the conversation continues
        self.bot.restart()
        tg.push_text(STRANGER, f"/start {CODE}")            # the used code is worthless now
        tg.push_text(OWNER, "j-after restart")
        tg.wait_text(OWNER, "echo: j-after restart", timeout=15)
        after = [c for c in self.bot.agent_calls() if "j-after" in (c.get("prompt") or "")][-1]
        self.assertEqual(after["session"], f"claude-sess-{first['pid']}")
        self.assertEqual(os.path.realpath(after["cwd"]), os.path.realpath(self.bot.project))
        self.assertEqual(tg.chat_text(STRANGER), "")
        self.assertEqual(tg.violations, [], "Bot API contract violations")
        assert_clean_logs(self, self.bot)


class DailyWorkJourney(BotTestCase):
    def test_tools_approval_file_secret_stop_and_free_again(self):
        self.activate("claude")
        # a Pro key typed in the chat is saved, but must never reach a log (CORE-E2E-34)
        self.say(f"/license {LICENSE}")
        self.expect("Could not download Pro", timeout=15)
        # a task with tool use: the step, the agent's words, then the rendered answer
        self.ask("[[scenario:tool]] j-check", "The file looks fine.")
        sid = f"claude-sess-{self.calls('j-check')[-1]['pid']}"
        # an approval inside the same conversation: allowed from the chat
        done = self.finished_prompts()
        self.say("[[scenario:perm]] j-push")
        self.expect("🔐 Claude wants to use Bash")
        self.click("ap:")
        self.expect("ran: git push origin main", timeout=15)
        self.tg.wait_for(lambda: self.finished_prompts() > done, 10, "the approved turn to end")
        self.assertEqual(self.calls("j-push")[-1]["session"], sid)
        # a generated file arrives as a document
        self.ask("[[scenario:file]] j-file", "I wrote report.txt")
        self.tg.wait_for(lambda: [c for c in self.tg.calls_of("sendDocument")
                                  if str(c["params"].get("chat_id")) == str(self.uid)],
                         10, "the generated file")
        # a secret in the answer is masked before it leaves the computer
        self.ask("[[scenario:secret]] j-secret", "keep it safe")
        sent = " ".join(str(c["params"].get("text", "")) for c in self.tg.calls
                        if str(c["params"].get("chat_id")) == str(self.uid))
        self.assertNotIn("sk-ant-api03-AAAA", sent)
        # a long run is stopped from the card, and the agent process is gone
        self.say("[[scenario:slow]] j-slow")
        self.tg.wait_for(lambda: self.calls("j-slow"), 10, "slow agent start")
        self.click("r:stop:")
        self.expect("🛑 Stopped after")
        # right after "Stopped", without waiting for the stopped turn to end: the bot waits
        # for the chat to be released instead of answering "already running"
        self.ask("j-after stop", "echo: j-after stop")
        pid = self.calls("j-slow")[-1]["pid"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.1)
        self.assertFalse(_alive(pid), "agent process survived Stop")
        self.assertNotIn("already running", self.text())
        assert_clean_logs(self, self.bot)


class SecretFileJourney(BotTestCase):
    def offer(self, label):
        """(message_id, yes, no) of the Send unmasked / Keep masked offer for `label`."""
        for m in reversed(self.tg.chat_messages(self.uid)):
            if label in m["text"] and "🔒" in m["text"]:
                buttons = [b["callback_data"] for row in (m.get("markup") or {}).get(
                    "inline_keyboard", []) for b in row if b.get("callback_data", "").startswith("sf:")]
                yes = next((b for b in buttons if b.endswith(":y")), None)
                no = next((b for b in buttons if b.endswith(":n")), None)
                if yes and no:
                    return m["message_id"], yes, no
        return None

    def docs(self):
        return [c["params"]["document"] for c in self.tg.calls_of("sendDocument")
                if str(c["params"].get("chat_id")) == str(self.uid)]

    def test_credentials_go_out_masked_and_the_real_file_only_on_request(self):
        self.activate("claude")
        self.ask("[[scenario:secretfile]] j-secrets", "I wrote prod.env")
        env_offer = self.tg.wait_for(lambda: self.offer("prod.env"), 10,
                                     lambda: "the prod.env offer; chat:\n" + self.text())
        key_offer = self.tg.wait_for(lambda: self.offer("id_ed25519"), 10,
                                     lambda: "the key offer; chat:\n" + self.text())
        # the masked copy keeps names and comments, never values; the key is not sent at all
        masked = [d for d in self.docs() if d["filename"] == "prod.env"]
        self.assertEqual(len(masked), 1, self.docs())
        self.assertIn(b"DB_PASSWORD=", masked[0]["data"])
        self.assertIn(b"# production", masked[0]["data"])
        self.assertNotIn(b"hunter2", masked[0]["data"])
        self.assertFalse([d for d in self.docs() if d["filename"] == "id_ed25519"])
        everything = repr([c["params"] for c in self.tg.calls])
        self.assertNotIn("hunter2", everything)
        self.assertNotIn("ZmFrZS1rZXktbWF0ZXJpYWw", everything)
        # Keep masked for the key: nothing more is sent
        mid, _, no = key_offer
        self.tg.push_callback(self.uid, no, mid)
        self.tg.wait_for(lambda: self.offer("id_ed25519") is None, 10, "the key offer to close")
        # Send unmasked for prod.env: the real file, read from disk at the tap
        mid, yes, _ = env_offer
        self.tg.push_callback(self.uid, yes, mid)
        self.expect("Unmasked file sent at your request")
        real = [d for d in self.docs() if d["filename"] == "prod.env" and b"hunter2" in d["data"]]
        self.assertEqual(len(real), 1, self.docs())
        self.assertFalse([d for d in self.docs() if d["filename"] == "id_ed25519"])
        assert_clean_logs(self, self.bot, extra=["ZmFrZS1rZXktbWF0ZXJpYWw"])


class CrashRecoveryJourney(BotTestCase):
    def test_killed_mid_run_comes_back_tells_the_owner_and_keeps_buttons_working(self):
        self.activate("claude")
        self.ask("j-warmup", "echo: j-warmup")
        sid = f"claude-sess-{self.calls('j-warmup')[-1]['pid']}"
        self.say("/menu")
        home_mid, _ = self.tg.wait_for(lambda: self.tg.find_button(self.uid, "h:new"), 10,
                                       "the home panel")
        self.say("[[scenario:slow]] j-crash")
        self.tg.wait_for(lambda: self.calls("j-crash"), 10, "slow agent start")
        self.tg.wait_for(lambda: self.tg.find_button(self.uid, "r:stop:"), 10, "the live card")
        pid = self.calls("j-crash")[-1]["pid"]
        self.addCleanup(_end, pid)
        self.bot.crash()                                    # no shutdown code runs
        self.bot.start()
        self.expect("The bot restarted while Claude was working in proj", timeout=15)
        self.assertFalse(self.tg.find_button(self.uid, "r:stop:"), "dead Stop button left")
        self.assertTrue(_alive(pid), "a restart must never end the owner's agent")
        # the home panel sent by the old process still works after the restart
        self.tg.push_callback(self.uid, "h:new", home_mid)
        self.expect("New session")
        self.ask("j-after crash", "echo: j-after crash")
        self.assertNotEqual(self.calls("j-after crash")[-1]["session"], sid)  # New session
        assert_clean_logs(self, self.bot)


# a stand-in for the closed Pro package: on only once a key is saved, and it brings /model
FAKE_PRO = """
import os


def activate(app, hooks):
    if not os.path.exists(app.cfg.license_file):
        app.pro_status = "no key yet"
        return False

    def model(app, chat_id, st, arg):
        st.set_model("claude", arg.strip())
        app.tg.send(chat_id, "Model saved: " + arg.strip())
    hooks.commands["/model"] = model
    app.pro_status = "fake Pro"
    return True
"""


class LicenseJourney(BotTestCase):
    """BUG-QA-01: the first /license turns Pro on at runtime, and a model picked with /model
    right after it reaches the agent without a restart."""

    @classmethod
    def prepare(cls, bot):
        pkg = os.path.join(bot.env["KICKAGENTS_PRO_PATH"], "kickagents_pro")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "__init__.py"), "w", encoding="utf-8") as f:
            f.write(FAKE_PRO)

    def test_model_picked_after_the_first_license_is_used_at_once(self):
        self.activate("claude")
        self.ask("j-free", "echo: j-free")
        self.assertNotIn("--model", self.calls("j-free")[-1]["argv"])
        self.say(f"/license {LICENSE}")
        self.expect("✅ Pro is on. fake Pro", timeout=15)
        self.say("/model fake-opus")
        self.expect("Model saved: fake-opus")
        self.ask("j-pro", "echo: j-pro")
        argv = self.calls("j-pro")[-1]["argv"]
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "fake-opus")
        assert_clean_logs(self, self.bot)


if __name__ == "__main__":
    unittest.main()
