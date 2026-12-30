"""Command and callback handlers (commands.py) and the App helpers they use (app.py):
/stop, /new and /cancel while a request runs, /whoami, /help, /diag, /license with a
fake pro_download, free-edition agent limits, Stop / Allow buttons, outdated menus.

Callbacks are checked to be answered exactly once, like the strict fake Bot API."""

import contextlib
import dataclasses
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from test_app import cfg, fake_app  # noqa: E402

from agentbot import app, approvals, commands, logs  # noqa: E402
from agentbot.config import Project  # noqa: E402
from agentbot.persist import Persist  # noqa: E402


def wait_until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class Case(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.dir = os.path.realpath(self._d.name)
        self.proj = os.path.join(self.dir, "proj")
        os.makedirs(self.proj)
        err = mock.patch.object(sys, "stderr", io.StringIO())
        err.start()
        self.addCleanup(err.stop)

    def bot(self, projects=None, **kw):
        if projects is None:
            projects = (Project("proj", self.proj),)
        c = cfg(projects, **kw)
        c = dataclasses.replace(c, log_path=os.path.join(self.dir, "audit.log"),
                                license_file=os.path.join(self.dir, "lic", "license.key"),
                                pro_dir=os.path.join(self.dir, "pro"))
        b = fake_app(c)
        return b, b.store.get(1)

    def cmd(self, b, text, chat_id=1):
        return b.handle_command(chat_id, b.store.get(chat_id), text)

    def texts(self, b):
        return [t for _c, t in b.tg.sent]

    def cbq(self, data, msg_id=10, user=1, text=None, cid="q"):
        msg = {"chat": {"id": 1}, "message_id": msg_id}
        if text is not None:
            msg["text"] = text
        return {"id": cid, "from": {"id": user}, "message": msg, "data": data}

    def tap(self, b, data, **kw):
        n = len(b.tg.cbq)
        b.handle_callback(self.cbq(data, **kw))
        answers = b.tg.cbq[n:]
        self.assertEqual(len(answers), 1, f"{data}: answered {len(answers)} times")
        return answers[0][1]


class SimpleCommandTests(Case):
    def test_stop_deactivates_and_persists(self):
        b, st = self.bot(default_backend="codex")
        saved = []
        b.persist.save_chat = lambda cid, s: saved.append((cid, s.active))
        st.active = True
        self.assertTrue(self.cmd(b, "/stop"))
        self.assertFalse(st.active)
        self.assertEqual(saved, [(1, False)])
        self.assertEqual(self.texts(b), ["⚪ Codex deactivated."])
        self.assertTrue(b.tg.menus)

    def test_unknown_command_is_not_handled(self):
        b, _ = self.bot()
        self.assertFalse(self.cmd(b, "/frobnicate now"))
        self.assertEqual(b.tg.sent + b.tg.markup, [])

    def test_command_word_is_case_insensitive(self):
        b, st = self.bot()
        st.active = True
        self.assertTrue(self.cmd(b, "/STOP"))
        self.assertFalse(st.active)

    def test_whoami_reports_state_without_secrets(self):
        b, st = self.bot(default_backend="claude")
        st.active, st.session = True, "sess-9"
        self.cmd(b, "/whoami")
        text = self.texts(b)[0]
        for part in ("chat_id: 1", f"directory: {self.proj}", "backend: claude (🟢 active)",
                     "model: (default)", "effort: default", "session: sess-9"):
            self.assertIn(part, text)
        self.assertNotIn("bot_token", text)
        st.active, st.session = False, None
        self.cmd(b, "/whoami")
        self.assertIn("⚪ off", self.texts(b)[1])
        self.assertIn("session: (new)", self.texts(b)[1])

    def test_help_free_and_pro(self):
        b, _ = self.bot()
        self.cmd(b, "/help")
        self.assertIn("Free edition", b.tg.markup[-1][1])
        b.hooks.help_lines = ["/bg - background tasks"]
        self.cmd(b, "/help")
        self.assertIn("**Pro**\n/bg - background tasks", b.tg.markup[-1][1])
        self.assertNotIn("Free edition", b.tg.markup[-1][1])

    def test_start_menu_and_projects_show_panels(self):
        b, _ = self.bot()
        self.cmd(b, "/start")
        self.cmd(b, "/menu")
        self.cmd(b, "/projects")
        self.assertEqual(len(b.tg.markup), 3)
        self.assertIn("proj", json.dumps(b.tg.markup[2][2]))

    def test_setup_turns_the_agent_off_and_starts_the_wizard(self):
        b, st = self.bot(default_backend="claude")
        st.active = True
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            self.cmd(b, "/setup")
        self.assertFalse(st.active)
        self.assertIn("No agent CLI found", b.tg.markup[-1][1])
        self.assertTrue(b.wiz().active(1))


class RunningRequestTests(Case):
    def _sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        return p

    def test_setup_while_running_asks_instead_of_killing(self):
        # N1: /setup and "Add or remove projects" leave a running task alone and offer Stop
        b, st = self.bot(default_backend="claude")
        p = self._sleeper()
        st.active, st.running, st.proc = True, True, p
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            self.cmd(b, "/setup")
            b.handle_callback(self.cbq("h:setup"))
            b.handle_callback(self.cbq("h:setprj", msg_id=12))
        self.assertIsNone(p.poll())
        self.assertFalse(st.cancelled)
        self.assertTrue(st.active)
        self.assertFalse(b.wiz().active(1))
        self.assertEqual(len(b.tg.markup), 3)
        for _c, text, markup in b.tg.markup:
            self.assertIn("still running", text)
            self.assertIn("h:cancel", json.dumps(markup))
        st.running = False                            # the task ended: setup opens
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            b.handle_callback(self.cbq("h:setup", msg_id=11))
        self.assertTrue(b.wiz().active(1))
        self.assertFalse(st.active)
        b.wiz().chats.clear()
        st.active = True
        with mock.patch("agentbot.wizard.find_repos", return_value=[]):
            b.handle_callback(self.cbq("h:setprj", msg_id=13))   # the shortcut opens too
        self.assertEqual(b.wiz().chats[1]["step"], "projects")
        self.assertFalse(st.active)

    def test_new_while_running_kills_the_agent_and_clears_the_session(self):
        b, st = self.bot(default_backend="claude")
        p = self._sleeper()
        st.active, st.running, st.proc, st.session, st.gen = True, True, p, "s1", 3
        self.cmd(b, "/new")
        # SIGKILL; Windows has no signals: the job is ended with exit code 1
        self.assertEqual(p.wait(timeout=5), 1 if os.name == "nt" else -9)
        self.assertTrue(st.cancelled)
        self.assertIsNone(st.session)
        self.assertEqual(st.gen, 4)
        self.assertEqual(self.texts(b), ["🧹 New conversation - previous context cleared."])

    def test_reset_alias_when_idle(self):
        b, st = self.bot(default_backend="claude")
        st.active, st.session = True, "s1"
        self.cmd(b, "/reset")
        self.assertIsNone(st.session)
        self.assertFalse(st.cancelled)                # nothing was running

    def test_cancel_running_tolerates_a_vanished_process(self):
        b, st = self.bot()
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        st.running = True
        st.proc = SimpleNamespace(pid=gone.pid, poll=lambda: None)
        b._cancel_running(st)                         # ProcessLookupError is swallowed
        self.assertTrue(st.cancelled)

    def test_cancel_with_finished_process_does_not_signal(self):
        b, st = self.bot()
        st.running = True
        st.proc = SimpleNamespace(pid=1, poll=lambda: 0)   # pid 1 must never be signalled
        b._cancel_running(st)
        self.assertTrue(st.cancelled)

    def test_cancel_paths(self):
        b, st = self.bot()
        self.cmd(b, "/cancel")
        self.assertEqual(self.texts(b)[-1], "Nothing is running.")
        st.running = True
        self.cmd(b, "/esc")
        self.assertEqual(self.texts(b)[-1], "🛑 Interrupted the current request.")
        self.assertTrue(st.cancelled)

    def test_cancel_handled_by_pro_hook(self):
        b, st = self.bot()
        stopped = []
        b.hooks.on("cancel", lambda a, cid, s: stopped.append(cid) or True)
        self.cmd(b, "/cancel")
        self.assertEqual(stopped, [1])
        self.assertNotIn("Nothing is running.", self.texts(b))

    def test_stop_button_stops_only_the_current_run(self):
        b, st = self.bot()
        emitted = []
        b.hooks.on("cancel", lambda a, cid, s: emitted.append(cid))
        st.running, st.run_token = True, "b2"
        self.assertEqual(self.tap(b, "r:stop:a1"), "This task has already ended")  # earlier run
        self.assertFalse(st.cancelled)
        self.assertEqual(self.tap(b, "r:stop:b2", msg_id=11), "Stopping…")
        self.assertTrue(st.cancelled)
        self.assertEqual(emitted, [1])
        st.running = False
        self.assertEqual(self.tap(b, "r:stop:b2", msg_id=12), "This task has already ended")

    def test_stop_button_from_before_a_restart_or_an_old_generation_does_nothing(self):
        b, st = self.bot()
        st.running = True                     # a run after a restart: gen is 0 again,
        st.gen = 0                            # the old card said r:stop:0 (gen-based ids)
        self.assertEqual(self.tap(b, "r:stop:0"), "This task has already ended")
        self.assertEqual(self.tap(b, "r:stop:", msg_id=13), "This task has already ended")
        self.assertFalse(st.cancelled)


class AgentChoiceTests(Case):
    def test_free_edition_without_projects_activates_then_blocks_switch(self):
        b, st = self.bot(projects=(), restrict_to_project=False)
        self.cmd(b, "/claude")
        self.assertTrue(st.active)
        self.assertIn("Claude activated in:", self.texts(b)[-1])
        self.cmd(b, "/codex")
        self.assertEqual(st.backend, "claude")
        self.assertIn("free edition uses one agent: Claude", self.texts(b)[-1])
        self.assertIn("TG_AGENT_DEFAULT_AGENT=codex", self.texts(b)[-1])

    def test_pro_allows_switching(self):
        b, st = self.bot(projects=(), restrict_to_project=False)
        b.hooks.allows_fn = lambda feature, n: True
        self.cmd(b, "/claude")
        self.cmd(b, "/codex")
        self.assertEqual(st.backend, "codex")
        self.assertTrue(st.active)

    def test_configured_default_agent_is_the_only_one(self):
        b, st = self.bot(default_backend="cursor")
        self.cmd(b, "/claude")
        self.assertIn("one agent: Cursor", self.texts(b)[-1])
        self.cmd(b, "/cursor")                      # the default itself is fine
        self.assertIn("Agent: Cursor", b.tg.markup[-1][1])

    def test_new_without_agent_asks_and_button_activates(self):
        b, st = self.bot()
        self.cmd(b, "/new")
        text, kb = b.tg.markup[-1][1], b.tg.markup[-1][2]
        self.assertEqual(text, "Choose the agent for this bot session:")
        self.assertEqual([x["callback_data"] for x in kb["inline_keyboard"][0]],
                         ["bck:claude", "bck:cursor", "bck:codex"])
        self.assertEqual(st.pending_action, "new")
        self.assertEqual(self.tap(b, "bck:codex"), "Agent: Codex")
        self.assertTrue(st.active)
        self.assertEqual(st.backend, "codex")
        self.assertEqual(st.pending_action, "")
        self.assertIn("Codex activated", self.texts(b)[-1])
        self.assertEqual(b.tg.edits[-1][2], "Agent: Codex")

    def test_agent_buttons_reject_unknown_and_second_agent(self):
        b, st = self.bot(default_backend="claude")
        self.assertEqual(self.tap(b, "bck:gemini"), "Agent is not available")
        self.assertEqual(self.tap(b, "bck:codex", msg_id=2), "Switching agents is Pro")
        self.assertEqual(st.backend, "claude")

    def test_agent_button_without_pending_action_shows_project_actions(self):
        b, st = self.bot()
        self.assertEqual(self.tap(b, "bck:claude"), "Agent: Claude")
        self.assertIn("Agent: Claude", b.tg.markup[-1][1])
        self.assertFalse(st.active)

    def test_pending_pro_action_runs_after_agent_pick(self):
        b, st = self.bot()
        calls = []
        b.hooks.commands["/model"] = lambda a, cid, s, arg: calls.append(("model", s.backend))
        st.pending_action = "model"
        self.tap(b, "bck:cursor")
        self.assertEqual(calls, [("model", "cursor")])

    def test_pending_pro_action_without_pro_falls_back_to_project_actions(self):
        b, st = self.bot()
        st.pending_action = "limits"
        self.tap(b, "bck:claude")
        self.assertIn("📁 proj", b.tg.markup[-1][1])


class ProjectActionCallbackTests(Case):
    def test_resume_without_pro_starts_new(self):
        b, st = self.bot(default_backend="claude")
        self.assertIsNone(self.tap(b, "act:resume"))
        self.assertTrue(st.active)
        self.assertIn("▶️ Resume selected", b.tg.edits[0][2])
        self.assertIn("Claude activated", self.texts(b)[-1])

    def test_resume_with_pro_runs_its_resume(self):
        b, st = self.bot(default_backend="claude")
        seen = []
        b.hooks.commands["/resume"] = lambda a, cid, s, arg: seen.append((s.active, arg))
        text, markup = b._project_actions_payload(st, intro="Hi")
        self.assertTrue(text.startswith("Hi\n\n📁 proj"))
        self.assertEqual([x["text"] for x in markup["inline_keyboard"][0]], ["new", "resume"])
        self.tap(b, "act:resume")
        self.assertEqual(seen, [(True, "")])

    def test_resume_with_pro_asks_for_agent_first(self):
        b, st = self.bot()
        b.hooks.commands["/resume"] = lambda *a: self.fail("must wait for the agent")
        self.tap(b, "act:resume")
        self.assertEqual(st.pending_action, "resume")
        self.assertIn("choose once when needed", b.tg.edits[0][2])

    def test_unknown_action_is_only_answered(self):
        b, _ = self.bot()
        self.assertIsNone(self.tap(b, "act:explode"))
        self.assertEqual(b.tg.sent + b.tg.markup + b.tg.edits, [])

    def test_outdated_project_button_redraws_the_list(self):
        b, st = self.bot()
        self.assertEqual(self.tap(b, "prj:prj999"), "This menu is outdated")
        self.assertTrue(b.tg.edits)                   # the list is redrawn in place

    def test_project_button_for_a_path_outside_the_projects_is_refused(self):
        b, st = self.bot()
        outside = os.path.join(self.dir, "outside")
        os.makedirs(outside)
        tok = st.token("prj", outside)
        self.assertEqual(self.tap(b, "prj:" + tok), "This menu is outdated")
        self.assertEqual(st.cwd, self.proj)

    def test_project_button_without_editable_message_sends_actions(self):
        b, st = self.bot()
        tok = st.token("prj", self.proj)
        q = self.cbq("prj:" + tok)
        del q["message"]["message_id"]
        b.handle_callback(q)
        self.assertEqual(b.tg.cbq, [("q", "proj")])
        self.assertIn("📁 proj", b.tg.markup[-1][1])

    def test_title_falls_back_to_folder_name(self):
        b, st = self.bot(projects=(), restrict_to_project=False)
        st.cwd = self.proj
        self.assertIn("📁 proj\n", b._project_action_selected_text(st, "x"))

    def test_edit_callback_message_needs_a_message(self):
        b, _ = self.bot()
        self.assertFalse(b._edit_callback_message({"id": "q"}, "t"))


class CallbackGuardTests(Case):
    def test_stranger_tap_is_answered_and_ignored(self):
        b, st = self.bot()
        self.assertIsNone(self.tap(b, "bck:claude", user=666))
        self.assertFalse(st.backend_chosen)
        self.assertEqual(b.tg.edits + b.tg.sent, [])

    def test_double_tap_acts_once(self):
        b, st = self.bot()
        self.tap(b, "bck:claude", cid="a")
        n_edits = len(b.tg.edits)
        self.assertIsNone(self.tap(b, "bck:claude", cid="b"))
        self.assertEqual(len(b.tg.edits), n_edits)

    def test_unknown_data_is_answered(self):
        b, _ = self.bot()
        self.assertIsNone(self.tap(b, "zzz:1"))

    def test_approval_button_without_broker(self):
        b, _ = self.bot()
        with mock.patch.object(approvals, "BROKER", None):
            self.assertEqual(self.tap(b, "ap:1:y"), "This request has already been answered")

    def test_pro_callback_prefix_is_dispatched(self):
        b, _ = self.bot()
        got = []

        def handler(a, q, cid, s, data):
            got.append(data)
            a.tg.answer_cbq(q["id"])
        b.hooks.callbacks["pro:"] = handler
        self.tap(b, "pro:x")
        self.assertEqual(got, ["pro:x"])


class AllowBlockedTests(Case):
    def setUp(self):
        super().setUp()
        self.b, self.st = self.bot(default_backend="codex")
        self.st.gen = 2
        self.st.blocked_actions = ["rm -rf build"]
        self.st.blocked_key = "2.k2"
        self.delivered = threading.Event()
        self.args = []

        def deliver(chat_id, st, user_id, prompt, metas):
            self.args.append((chat_id, user_id, prompt, metas))
            self.delivered.set()
        self.b._deliver = deliver
        self.msg = "🔐 Blocked\n\nAllow and continue?"

    def test_expired_generation(self):
        self.assertEqual(self.tap(self.b, "ab:1:y", text=self.msg), "This request has expired")
        self.assertTrue(self.b.tg.edits[-1][2].endswith("(expired)"))
        self.st.gen = 3                                  # the context changed after the offer
        self.assertEqual(self.tap(self.b, "ab:2.k2:y", text=self.msg),
                         "This request has expired")
        self.assertFalse(self.delivered.is_set())

    def test_a_button_of_an_earlier_offer_does_not_act_on_a_later_one(self):
        # the old format and an earlier offer in the same generation: both expired
        self.assertEqual(self.tap(self.b, "ab:2:y", text=self.msg), "This request has expired")
        self.assertEqual(self.tap(self.b, "ab:2.k1:y", text=self.msg, msg_id=5),
                         "This request has expired")
        self.assertEqual(self.st.blocked_actions, ["rm -rf build"])
        self.assertFalse(self.delivered.is_set())

    def test_a_button_from_before_a_restart_is_expired(self):
        self.st.blocked_key = ""                         # transient: empty after a restart
        self.assertEqual(self.tap(self.b, "ab::y", text=self.msg), "This request has expired")
        self.assertFalse(self.st.allow_all_once)

    def test_nothing_blocked_is_expired(self):
        self.st.blocked_actions = []
        self.assertEqual(self.tap(self.b, "ab:2.k2:y"), "This request has expired")
        self.assertEqual(self.b.tg.edits[-1][2], "🔐\n\n(expired)")

    def test_skip(self):
        self.assertEqual(self.tap(self.b, "ab:2.k2:n", text=self.msg), "Skipped")
        self.assertEqual(self.st.blocked_actions, [])
        self.assertEqual(self.b.tg.edits[-1][2], "🔐 Blocked\n\n❌ Skipped")
        self.assertFalse(self.st.allow_all_once)

    def test_allow_while_running_is_refused(self):
        self.st.running = True
        self.assertEqual(self.tap(self.b, "ab:2.k2:y", text=self.msg),
                         "A task is running: try again when it ends")
        self.assertEqual(self.st.blocked_actions, ["rm -rf build"])

    def test_allow_continues_with_the_blocked_actions(self):
        self.assertEqual(self.tap(self.b, "ab:2.k2:y", text=self.msg), "Allowed: continuing")
        self.assertTrue(self.delivered.wait(3))
        chat_id, user_id, prompt, metas = self.args[0]
        self.assertEqual((chat_id, user_id, metas), (1, 1, []))
        self.assertIn("- rm -rf build", prompt)
        self.assertTrue(self.st.allow_all_once)
        self.assertTrue(self.st.running)               # claimed before the thread starts
        self.assertEqual(self.b.tg.edits[-1][2], "🔐 Blocked\n\n✅ Allowed: continuing")


class FakeProDownload:
    """Stands in for agentbot.pro_download: no network, records the install call."""

    class DownloadError(Exception):
        pass

    def __init__(self, installed=False, error=None, version="1.2.3", gate=None):
        self._installed, self.error, self.version = installed, error, version
        self.calls, self.gate = [], gate

    def installed(self):
        return self._installed

    def install(self, key, server, pro_dir):
        self.calls.append((key, server, pro_dir))
        if self.gate is not None:
            self.gate.wait(5)
        if isinstance(self.error, BaseException):
            raise self.error
        if self.error:
            raise self.DownloadError(self.error)
        return self.version


class LicenseTests(Case):
    def run_license(self, b, arg, fake, load_pro=lambda a: None, answers=1):
        """Send /license; a download answers from its thread: wait for `answers` more."""
        with mock.patch.object(commands, "pro_download", fake), \
                mock.patch.object(commands.hooks, "load_pro", load_pro):
            self.cmd(b, "/license" + (" " + arg if arg else ""))
            if not fake._installed and arg.strip() and answers:
                self.assertTrue(wait_until(lambda: len(self.texts(b)) >= 1 + answers))
                self.assertTrue(wait_until(lambda: not commands._PRO_DOWNLOAD.locked()))

    def read_key(self, b):
        with open(b.cfg.license_file, encoding="utf-8") as f:
            return f.read()

    def test_without_key_shows_the_offer(self):
        b, _ = self.bot()
        b.pro_status = "key expired"
        self.run_license(b, "", FakeProDownload())
        self.assertIn("Free edition. (key expired)", b.tg.markup[-1][1])
        self.assertFalse(os.path.exists(b.cfg.license_file))

    def test_key_is_saved_privately_then_downloaded(self):
        b, _ = self.bot()
        fake = FakeProDownload()
        self.run_license(b, "  KEY-123  ", fake)
        self.assertEqual(self.read_key(b), "KEY-123\n")
        if os.name != "nt":  # Windows: no Unix modes
            self.assertEqual(stat.S_IMODE(os.stat(b.cfg.license_file).st_mode), 0o600)
        self.assertEqual(fake.calls, [("KEY-123  ", b.cfg.license_server, b.cfg.pro_dir)])
        self.assertTrue(self.texts(b)[0].startswith("⬇️ Downloading Pro..."))
        self.assertIn("Key saved, but the Pro package is not installed", self.texts(b)[-1])
        with open(b.cfg.log_path, encoding="utf-8") as f:
            ev = json.loads(f.readline())
        self.assertEqual((ev["event"], ev["version"]), ("pro_downloaded", "1.2.3"))

    def test_download_error_keeps_the_key(self):
        b, _ = self.bot()
        self.run_license(b, "K", FakeProDownload(error="the license server did not accept"))
        self.assertIn("❌ Could not download Pro: the license server did not accept",
                      self.texts(b)[-1])
        self.assertEqual(self.read_key(b), "K\n")

    def test_installed_package_is_not_downloaded_and_activation_reports(self):
        b, _ = self.bot()
        fake = FakeProDownload(installed=True)

        def refuse(a):
            a.pro_status = "this key belongs to another account"
            return None
        self.run_license(b, "K", fake, refuse)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.texts(b), ["❌ this key belongs to another account"])

    def test_activation_turns_pro_on_and_reapplies_the_edition(self):
        b, _ = self.bot()
        b.cfg = dataclasses.replace(b.cfg, allowed_ids={1, 2})

        def activate(a):
            a.pro_status = "valid until 2027"
            a.hooks.text_transforms.append(str.upper)
            return object()
        self.run_license(b, "K", FakeProDownload(installed=True), activate)
        self.assertEqual(self.texts(b), ["✅ Pro is on. valid until 2027"])
        self.assertEqual({cid for cid, _ in b.tg.menus}, {1, 2})

    def test_download_runs_off_the_polling_thread(self):
        b, _ = self.bot()
        gate = threading.Event()
        self.addCleanup(gate.set)
        fake = FakeProDownload(gate=gate)
        with mock.patch.object(commands, "pro_download", fake), \
                mock.patch.object(commands.hooks, "load_pro", lambda a: None):
            self.cmd(b, "/license K")                     # returns while the download waits
            self.assertTrue(wait_until(lambda: fake.calls))
            self.assertEqual(len(self.texts(b)), 1)
            self.assertIn("the bot keeps working", self.texts(b)[0])
            self.cmd(b, "/license K2")                    # a second one does not start
            self.assertIn("already being downloaded", self.texts(b)[-1])
            self.assertEqual(len(fake.calls), 1)
            gate.set()
            self.assertTrue(wait_until(lambda: "Key saved" in self.texts(b)[-1]))
            self.assertTrue(wait_until(lambda: not commands._PRO_DOWNLOAD.locked()))

    def test_any_install_failure_is_answered(self):
        for error in (OSError(28, "No space left on device"),
                      __import__("tarfile").ReadError("not a gzip file")):
            b, _ = self.bot()
            self.run_license(b, "K", FakeProDownload(error=error))
            self.assertTrue(self.texts(b)[-1].startswith("❌ Could not install Pro:"),
                            self.texts(b))
            self.assertIn("key is saved", self.texts(b)[-1])
            self.assertEqual(self.read_key(b), "K\n")

    def test_activation_failure_is_answered(self):
        b, _ = self.bot()

        def boom(a):
            raise RuntimeError("menu refresh failed")
        self.run_license(b, "K", FakeProDownload(), boom)
        self.assertEqual(self.texts(b)[-1], "❌ Pro could not be turned on: menu refresh failed")
        self.assertFalse(commands._PRO_DOWNLOAD.locked())

    def test_unwritable_key_location(self):
        b, _ = self.bot()
        blocker = os.path.join(self.dir, "afile")
        with open(blocker, "w") as f:
            f.write("x")
        b.cfg = dataclasses.replace(b.cfg, license_file=os.path.join(blocker, "license.key"))
        fake = FakeProDownload()
        self.run_license(b, "K", fake, answers=0)         # answered at once, nothing started
        self.assertEqual(len(self.texts(b)), 1)
        self.assertTrue(self.texts(b)[0].startswith("⚠️ Cannot save the key:"))
        self.assertEqual(fake.calls, [])
        self.assertNotIn("K\n", self.texts(b)[0])


class DiagTests(Case):
    def test_diag_report_is_sent_from_a_thread(self):
        b, _ = self.bot()
        with mock.patch.object(commands.diag, "report", lambda a: "REPORT OK"):
            self.cmd(b, "/diag")
            self.assertTrue(wait_until(lambda: b.tg.markup))
        self.assertEqual(self.texts(b), ["REPORT OK"])
        self.assertEqual(b.tg.markup[0][1], "Anything else?")

    def test_diag_failure_is_reported(self):
        b, _ = self.bot()

        def boom(a):
            raise RuntimeError("disk on fire")
        with mock.patch.object(commands.diag, "report", boom):
            self.cmd(b, "/diag")
            self.assertTrue(wait_until(lambda: b.tg.sent))
        self.assertEqual(self.texts(b), ["⚠️ /diag failed: disk on fire"])


class AppHelperTests(Case):
    def test_audit_appends_private_json_lines(self):
        b, _ = self.bot()
        b.audit(event="x", n=1)
        b.audit(event="y", text="ü")
        with open(b.cfg.log_path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([r["event"] for r in rows], ["x", "y"])
        self.assertIn("ts", rows[0])
        if os.name != "nt":  # Windows: no Unix modes
            self.assertEqual(stat.S_IMODE(os.stat(b.cfg.log_path).st_mode), 0o600)

    def test_audit_masks_secrets_in_text_values(self):
        b, _ = self.bot()
        token = "ghp_" + "a" * 36
        b.audit(event="prompt", prompt=f"deploy with {token}", n=3)
        with open(b.cfg.log_path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn(token, raw)
        row = json.loads(raw)
        self.assertIn("[hidden]", row["prompt"])
        self.assertEqual(row["n"], 3)

    def test_audit_never_raises_and_says_so_once(self):
        b, _ = self.bot()
        b.cfg = dataclasses.replace(b.cfg, log_path=os.path.join(self.dir, "no", "a.log"))
        with mock.patch.dict(logs._last_warned, clear=True), \
                self.assertLogs("agentbot.app", "WARNING") as logged:
            b.audit(event="x")
            b.audit(event="y")
        self.assertEqual(len(logged.output), 1)
        self.assertIn("cannot write the audit log", logged.output[0])

    def test_apply_edition_restores_the_full_project_list(self):
        b, _ = self.bot()
        more = tuple(Project(f"p{i}", self.proj) for i in range(4))
        b._full_projects = more
        b.hooks.allows_fn = lambda feature, n: True
        b.apply_edition()
        self.assertEqual(len(b.cfg.projects), 4)
        self.assertEqual(b._project_notice, "")

    def test_apply_edition_turns_the_model_choice_on_and_off(self):
        # BUG-QA-01: after /license the saved /model choice was ignored until a restart
        b, st = self.bot()
        b._normalize_restored_state()                     # started free: choice not used
        st.claude_model = "opus"
        self.assertEqual(st.model_for("claude"), "")
        b.hooks.commands["/model"] = lambda *a: None      # Pro turned on at runtime
        b.apply_edition()
        self.assertEqual(st.model_for("claude"), "opus")
        self.assertTrue(b.store.get(99).model_choice)     # a chat opened after it too
        b.hooks.commands.clear()                          # Pro turned off again
        b.apply_edition()
        self.assertEqual((st.model_for("claude"), b.store.get(99).model_for("claude"),
                          b.store.get(100).model_choice), ("", "", False))

    def test_ensure_allowed_state_moves_back_into_the_projects(self):
        b, st = self.bot(default_backend="claude")
        st.cwd, st.active, st.session, st.gen = os.path.join(self.dir, "gone"), True, "s", 1
        b._ensure_allowed_state(1, st)
        self.assertEqual((st.cwd, st.active, st.session, st.gen), (self.proj, False, None, 2))

    def test_normalize_restored_state_keeps_pro_models_unused_and_fixes_bad_dirs(self):
        b, st = self.bot()
        st.claude_model, st.codex_effort = "opus", "high"
        st.cwd, st.active = "/definitely/not/here", True
        b._normalize_restored_state()
        # Pro did not load: the choice is not used, but it is back when Pro is
        self.assertEqual((st.model_for("claude"), st.effort_for("codex")), ("", ""))
        self.assertEqual((st.claude_model, st.codex_effort), ("opus", "high"))
        self.assertFalse(b.store.get(99).model_choice)       # a new chat too
        self.assertEqual(st.cwd, self.proj)
        self.assertFalse(st.active)

    def test_login_notice_and_limit_notice(self):
        b, st = self.bot(default_backend="codex")
        b._login_notice(1, st)
        self.assertIn("run `codex login --device-auth`", self.texts(b)[-1])
        st.backend = "cursor"
        b._login_notice(1, st)
        self.assertIn("Cursor is not logged in", self.texts(b)[-1])
        st.limit_reset_epoch = time.time() - 10           # already past: no time shown
        b._limit_notice(1, st)
        self.assertEqual(self.texts(b)[-1], "🛑 Usage limit reached. Resend your request then.")

    def test_startup_setup_without_owner_prints_pairing_link(self):
        b, _ = self.bot()
        b.cfg = dataclasses.replace(b.cfg, allowed_ids=set(), setup_code="ABC")
        b.tg.call = lambda m, p, timeout=0: {"result": {"username": "mybot"}}
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            b._startup_setup()
        self.assertIn("https://t.me/mybot?start=ABC", out.getvalue())

        def down(m, p, timeout=0):
            raise OSError("offline")
        b.tg.call = down
        with mock.patch.object(sys, "stdout", out):
            b._startup_setup()
            b.cfg = dataclasses.replace(b.cfg, setup_code="")
            b._startup_setup()
        self.assertIn("send /start ABC to your bot", out.getvalue())
        self.assertIn("No owner", out.getvalue())

    def test_startup_setup_starts_wizard_when_no_projects(self):
        b, _ = self.bot(projects=())
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            b._startup_setup()
        self.assertIn("No agent CLI found", b.tg.markup[-1][1])

    def test_a_restart_does_not_repeat_the_setup_prompt(self):
        b, _ = self.bot(projects=())
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            b._startup_setup()
            b._startup_setup()                      # the bot restarted
        self.assertEqual(len([m for m in b.tg.markup if "No agent CLI found" in m[1]]), 1)
        b.store.get(1).setup_prompted -= 13 * 3600  # half a day later: ask again
        with mock.patch("agentbot.wizard.find_agents", return_value=[]):
            b._startup_setup()
        self.assertEqual(len([m for m in b.tg.markup if "No agent CLI found" in m[1]]), 2)

    def test_set_menu_respects_configured_menu(self):
        b, st = self.bot(default_backend="claude", menu_commands=("help",))
        st.active = True
        b.set_menu_for(1, st)
        self.assertEqual([c["command"] for c in b.tg.menus[-1][1]], ["help"])


class AppRunLoopTests(Case):
    """App.run with a scripted get_updates: the loop survives transport errors, not-ok
    answers and a failing handler, and reports requests cut by a restart."""

    def test_run_loop(self):
        b, st = self.bot(default_backend="claude")
        b.started_at = time.time()
        b.persist = SimpleNamespace(save_chat=lambda *a: None,
                                    pop_pending=lambda: [{"chat_id": 1,
                                                          "prompt": "build the thing"}])
        handled = []

        def handle_message(msg):
            handled.append(msg["text"])
            if msg["text"] == "boom":
                raise RuntimeError("handler bug")
        b.handle_message = handle_message
        b.handle_callback = lambda q: handled.append("cbq:" + q["data"])

        class Stop(BaseException):              # the loop catches Exception
            pass
        script = [OSError("net down"), {"ok": False},
                  {"ok": True, "result": [
                      {"update_id": 5, "message": {"text": "boom"}},
                      {"update_id": 6, "message": {"text": "hi"}},
                      {"update_id": 7, "callback_query": {"data": "x"}},
                      {"update_id": 8}]}]
        offsets = []

        def get_updates(offset):
            offsets.append(offset)
            if not script:
                raise Stop()
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        b.tg.get_updates = get_updates
        sleeps = []
        with mock.patch.object(app.time, "sleep", sleeps.append), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(approvals, "BROKER", None), \
                mock.patch.object(b.cfg, "approvals", False, create=True), \
                self.assertLogs("agentbot.app", "ERROR") as logged:
            with self.assertRaises(Stop):
                b.run()
        self.assertEqual(handled, ["boom", "hi", "cbq:x"])
        self.assertEqual(offsets, [None, None, None, 9])
        self.assertEqual(sleeps, [3, 3])
        self.assertIn("The bot restarted while your request was running (“build the thing”)",
                      self.texts(b)[0])
        # the failing update is logged with its traceback, the loop goes on
        self.assertIn("update 5 failed", logged.output[0])
        self.assertIn("RuntimeError: handler bug", logged.output[0])


class RestartNoticeTests(Case):
    """Runs that were going when the bot stopped: one notice each, the dead Stop button
    removed, nothing killed, and a broken journal never stops the startup."""

    def notices(self, entries, alive=None, resume=False, calls=None, call_error=None):
        b, _st = self.bot(default_backend="claude")
        b.persist = SimpleNamespace(pop_pending=lambda: entries)

        def call(method, params, timeout=None):
            if calls is not None:
                calls.append((method, params))
            if call_error:
                raise call_error
            return {"ok": True}
        b.tg.call = call
        if resume:
            b.hooks.commands["/resume"] = lambda *a: None
        with mock.patch.object(app.oscompat, "pid_alive", return_value=alive) as pa, \
                mock.patch.object(app.oscompat, "kill_tree") as kill:
            b._restart_notices()
        kill.assert_not_called()                         # never kills anything
        return b, pa

    def test_names_the_agent_and_folder_and_removes_the_stop_button(self):
        calls = []
        b, pa = self.notices([{"chat_id": 1, "prompt": "build it", "backend": "codex",
                               "cwd": "/w/my-app", "card": 55, "pid": 4242}],
                             alive=True, resume=True, calls=calls)
        [text] = self.texts(b)
        self.assertEqual(text, "⚠️ The bot restarted while Codex was working in `my-app` "
                               "(“build it”). The agent may still finish, but its answer "
                               "will not come here. Send the task again or /resume to continue.")
        self.assertEqual(calls, [("editMessageReplyMarkup", {
            "chat_id": 1, "message_id": 55,
            "reply_markup": json.dumps({"inline_keyboard": []})})])
        pa.assert_called_once_with(4242)

    def test_free_edition_does_not_offer_resume(self):
        b, _ = self.notices([{"chat_id": 1, "backend": "claude", "cwd": "/w/p"}])
        self.assertTrue(self.texts(b)[0].endswith("Send the task again to continue."))
        self.assertNotIn("/resume", self.texts(b)[0])

    def test_an_agent_that_is_gone_is_called_stopped(self):
        b, _ = self.notices([{"chat_id": 1, "backend": "claude", "cwd": "/w/p", "pid": 9}],
                            alive=False)
        self.assertIn("The agent has stopped too", self.texts(b)[0])

    def test_unknown_agent_and_long_prompt(self):
        b, _ = self.notices([{"chat_id": 1, "prompt": "x" * 100}])
        self.assertIn("while your request was running (“" + "x" * 60 + "…”)", self.texts(b)[0])

    def test_a_card_that_cannot_be_edited_still_gets_a_notice(self):
        b, _ = self.notices([{"chat_id": 1, "backend": "claude", "card": 3}],
                            call_error=RuntimeError("message to edit not found"))
        self.assertIn("The bot restarted while Claude was working", self.texts(b)[0])

    def test_chats_no_longer_allowed_are_skipped(self):
        b, _ = self.notices([{"chat_id": 999, "backend": "claude"},
                             {"chat_id": 1, "backend": "claude"}])
        self.assertEqual([c for c, _t in b.tg.sent], [1])

    def test_a_broken_journal_never_stops_the_startup(self):
        b, _st = self.bot()

        def broken():
            raise ValueError("bad file")
        b.persist = SimpleNamespace(pop_pending=broken)
        b._restart_notices()
        self.assertEqual(self.texts(b), [])

    def test_a_failing_send_does_not_stop_the_other_notices(self):
        b, _st = self.bot(default_backend="claude")
        b.cfg = dataclasses.replace(b.cfg, allowed_ids={1, 2})
        b.persist = SimpleNamespace(pop_pending=lambda: [{"chat_id": 1}, {"chat_id": 2}])
        sent = []

        def send(chat_id, text):
            if chat_id == 1:
                raise OSError("network")
            sent.append(chat_id)
        b.tg.send = send
        b._restart_notices()
        self.assertEqual(sent, [2])

    def test_spawn_journals_the_run_and_clears_it_at_the_end(self):
        b, st = self.bot(default_backend="claude")
        p = Persist(os.path.join(self.dir, "state.json"))
        b.persist = p
        st.cwd = self.proj
        seen = {}

        def fake_run(tg, cfg_, backend, prompt, cwd, session, chat_id, st_, runner_cls=None):
            st_.journal(card=7, pid=1234)
            seen.update(p.data["inflight"]["1"])
            return session, None
        with mock.patch("agentbot.intake.run_stream", fake_run):
            st.running = True
            b._spawn(1, st, 1, "do the thing")
            self.assertTrue(wait_until(lambda: not st.running))
        self.assertEqual((seen["prompt"], seen["backend"], seen["cwd"], seen["card"],
                          seen["pid"]), ("do the thing", "claude", self.proj, 7, 1234))
        self.assertEqual(p.data["inflight"], {})
        self.assertIsNone(st.journal)


if __name__ == "__main__":
    unittest.main()


class PollConflictTests(unittest.TestCase):
    """getUpdates 409: a webhook is removed; another polling copy is reported once."""

    def make(self):
        import io
        import urllib.error

        from test_app import cfg, fake_app

        bot = fake_app(cfg())
        bot.tg.call = lambda method, params, timeout=65: bot.tg.sent.append((0, method))

        def err(desc, code=409):
            return urllib.error.HTTPError("u", code, "Conflict", {},
                                          io.BytesIO(json.dumps({"description": desc}).encode()))
        return bot, err

    def test_a_rejected_token_exits_77_instead_of_retrying(self):
        bot, err = self.make()

        def call(method, params, timeout=65):
            raise err("Unauthorized", code=401)
        bot.tg.call = call
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            bot._poll_error(err("Unauthorized", code=401))
        self.assertEqual(stop.exception.code, 77)

    def test_a_401_that_getme_does_not_confirm_is_retried(self):
        # a proxy or a captive portal answering 401: getMe still works, the bot keeps going
        bot, err = self.make()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bot._poll_error(err("Unauthorized", code=401)), 3)
        self.assertIn((0, "getMe"), bot.tg.sent)

        def offline(method, params, timeout=65):
            raise OSError("network down")
        bot.tg.call = offline
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bot._poll_error(err("Unauthorized", code=401)), 3)

    def test_another_copy_that_keeps_every_update_ends_this_one_after_3_minutes(self):
        from agentbot import app as app_module
        bot, err = self.make()
        conflict = "Conflict: terminated by other getUpdates request"
        now = [1000.0]
        with mock.patch.object(app_module.time, "time", lambda: now[0]), \
                contextlib.redirect_stderr(io.StringIO()):
            bot._poll_error(err(conflict))
            now[0] += 179
            bot._poll_error(err(conflict))                 # still trying
            bot._poll_error(err("Bad Gateway", code=502))  # another error: not a conflict run
            now[0] += 1
            bot._poll_error(err(conflict))                 # counts from here again
            now[0] += 180
            with self.assertRaises(SystemExit) as stop:
                bot._poll_error(err(conflict))
        self.assertEqual(stop.exception.code, 76)

    def test_a_wrong_setting_exits_78(self):
        from agentbot import app as app_module
        with mock.patch.object(app_module.Config, "from_env",
                               side_effect=app_module.ConfigError("[fatal] TG_BOT_TOKEN is not set")), \
                mock.patch.object(app_module.logs, "setup"), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as stop:
            app_module.main()
        self.assertEqual(stop.exception.code, 78)
        self.assertIn("TG_BOT_TOKEN is not set", err.getvalue())

    def test_webhook_is_deleted(self):
        bot, err = self.make()
        self.assertEqual(bot._poll_error(err("Conflict: can't use getUpdates method while "
                                             "webhook is active")), 1)
        self.assertIn((0, "deleteWebhook"), bot.tg.sent)

    def test_second_copy_is_reported_once_an_hour(self):
        bot, err = self.make()
        conflict = "Conflict: terminated by other getUpdates request"
        with contextlib.redirect_stderr(io.StringIO()):
            wait = bot._poll_error(err(conflict))
            self.assertTrue(10 <= wait <= 30, wait)          # two copies: not in lockstep
            bot._poll_error(err(conflict))
        notices = [t for _, t in bot.tg.sent if "Another copy" in str(t)]
        self.assertEqual(len(notices), 1)

    def test_other_errors_retry_soon(self):
        bot, err = self.make()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bot._poll_error(err("Bad Gateway", 502)), 3)
