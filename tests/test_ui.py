"""The button home panel (agentbot/ui.py): screens, callback data limits, project and agent
choice, stale and double taps, one answer per tap."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import cfg, fake_app

from agentbot import ui
from agentbot.config import Project


def tap(bot, data, message_id=10):
    bot.handle_callback({"id": f"q{len(bot.tg.cbq)}", "from": {"id": 1}, "data": data,
                         "message": {"message_id": message_id, "chat": {"id": 1}}})


def all_data(markup):
    return [b.get("callback_data") for row in markup["inline_keyboard"] for b in row
            if b.get("callback_data")]


class UiTests(unittest.TestCase):
    def setUp(self):
        # switching to "ask me" starts the approval broker: keep it out of the global
        from unittest import mock

        from agentbot import approvals
        patch = mock.patch.object(approvals, "BROKER", object())
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = []
        for name in ("api", "web"):
            p = os.path.realpath(os.path.join(self.tmp.name, name))
            os.mkdir(p)
            self.paths.append(p)
        projects = tuple(Project(n, p) for n, p in zip(("api", "web"), self.paths))
        self.bot = fake_app(cfg(projects, default_backend="claude"))
        self.st = self.bot.store.get(1)

    def tearDown(self):
        self.tmp.cleanup()

    def last_screen(self):
        if self.bot.tg.edits:
            return self.bot.tg.edits[-1][2], self.bot.tg.edits[-1][3]
        return self.bot.tg.markup[-1][1], self.bot.tg.markup[-1][2]

    def test_every_screen_fits_the_callback_limit_and_uses_the_namespace(self):
        for screen in ui.SCREENS:
            text, markup = ui.render(self.bot, self.st, screen)
            self.assertTrue(text)
            for data in all_data(markup):
                self.assertLessEqual(len(data.encode()), 64)
                self.assertTrue(data.startswith("h:") or data.startswith("http"), data)

    def test_start_and_menu_open_the_home_panel(self):
        for cmd in ("/start", "/menu"):
            self.bot.handle_command(1, self.st, cmd)
            text, markup = self.bot.tg.markup[-1][1], self.bot.tg.markup[-1][2]
            self.assertIn("🏠 kickagents", text)
            self.assertIn("h:prj", all_data(markup))

    def test_resume_is_locked_in_the_free_edition(self):
        _, markup = ui.home(self.bot, self.st)
        self.assertIn("h:pro", all_data(markup))
        self.assertNotIn("h:res", all_data(markup))
        self.bot.hooks.commands["/resume"] = lambda *a: None
        _, markup = ui.home(self.bot, self.st)
        self.assertIn("h:res", all_data(markup))

    def test_project_pick_switches_folder_and_redraws_home(self):
        tap(self.bot, "h:prj")
        _, markup = self.last_screen()
        web = [d for d in all_data(markup) if d.startswith("h:p:1:")][0]
        tap(self.bot, web, message_id=11)
        self.assertEqual(self.st.cwd, self.paths[1])
        text, _ = self.last_screen()
        self.assertIn("📁 web", text)
        self.assertEqual(self.bot.tg.cbq[-1][1], "web")

    def test_a_changed_project_list_is_detected(self):
        tap(self.bot, "h:p:1:0000")
        self.assertEqual(self.bot.tg.cbq[-1][1], "The project list changed")
        self.assertNotEqual(self.st.cwd, self.paths[1])
        tap(self.bot, "h:p:9:abcd", message_id=12)
        self.assertEqual(self.bot.tg.cbq[-1][1], "The project list changed")

    def test_a_failing_button_is_still_answered(self):
        def broken(app, chat_id, st, arg):
            raise RuntimeError("pro bug")
        self.bot.hooks.commands["/model"] = broken
        with self.assertRaises(RuntimeError):
            tap(self.bot, "h:cmd:model")
        self.assertEqual(self.bot.tg.cbq[-1][1], ui.FAILED_TOAST)

    def test_unknown_and_legacy_buttons_redraw_instead_of_failing(self):
        tap(self.bot, "h:someday")
        self.assertEqual(self.bot.tg.cbq[-1][1], "This menu is outdated")
        self.assertIn("🏠 kickagents", self.last_screen()[0])
        tap(self.bot, "prj:prj99", message_id=13)            # token lost in a restart
        self.assertEqual(self.bot.tg.cbq[-1][1], "This menu is outdated")
        self.assertIn("Choose a project", self.last_screen()[0])

    def test_every_tap_is_answered_exactly_once(self):
        for i, data in enumerate(("h:home", "h:prj", "h:agt", "h:set", "h:help", "h:pro",
                                  "h:new", "h:cancel", "h:a:claude", "h:zzz")):
            before = len(self.bot.tg.cbq)
            tap(self.bot, data, message_id=100 + i)
            self.assertEqual(len(self.bot.tg.cbq) - before, 1, data)

    def test_double_tap_acts_once(self):
        tap(self.bot, "h:new")
        sends = len(self.bot.tg.edits) + len(self.bot.tg.markup)
        tap(self.bot, "h:new")
        self.assertEqual(len(self.bot.tg.edits) + len(self.bot.tg.markup), sends)
        self.assertEqual(len(self.bot.tg.cbq), 2)

    def test_new_session_activates_without_a_typed_command(self):
        self.st.session = "old"
        tap(self.bot, "h:new")
        self.assertTrue(self.st.active)
        self.assertIsNone(self.st.session)
        self.assertIn("New session", self.last_screen()[0])

    def test_switching_agent_is_pro_in_the_free_edition(self):
        self.st.backend, self.st.backend_chosen = "claude", True
        tap(self.bot, "h:a:codex")
        self.assertEqual(self.bot.tg.cbq[-1][1], "Switching agents is Pro")
        self.assertEqual(self.st.backend, "claude")
        self.assertIn("Pro adds", self.last_screen()[0])
        self.assertEqual(self.bot.tg.sent, [])               # no extra chat message

    def test_pro_shortcuts_only_open_registered_pro_commands(self):
        tap(self.bot, "h:cmd:model")
        self.assertEqual(self.bot.tg.cbq[-1][1], "This is a Pro feature")
        called = []
        self.bot.hooks.commands["/model"] = lambda app, chat_id, st, arg: called.append(chat_id)
        tap(self.bot, "h:cmd:model", message_id=20)
        self.assertEqual(called, [1])
        self.bot.hooks.commands["/stop"] = lambda *a: called.append("no")
        tap(self.bot, "h:cmd:stop", message_id=21)              # not a panel shortcut
        self.assertEqual(called, [1])

    def test_permissions_switch_from_settings(self):
        import dataclasses

        from agentbot import envfile
        path = os.path.join(self.tmp.name, "secrets.env")
        self.bot.cfg = dataclasses.replace(self.bot.cfg, secrets_path=path)
        self.bot.audit = lambda **kw: None
        _, markup = ui.settings(self.bot, self.st)
        self.assertIn("h:perm", all_data(markup))
        tap(self.bot, "h:perm:all")
        self.assertFalse(self.bot.cfg.approvals)
        self.assertEqual(self.bot.cfg.permission_mode, "bypassPermissions")
        self.assertIn("Now: allow everything", self.last_screen()[0])
        self.assertEqual(envfile.read(path)["TG_AGENT_APPROVALS"], "0")
        tap(self.bot, "h:perm:ask", message_id=11)
        self.assertTrue(self.bot.cfg.approvals)
        self.assertEqual(self.bot.cfg.permission_mode, "acceptEdits")
        self.assertEqual(envfile.read(path), {})

    def test_asking_starts_the_approval_broker_when_missing(self):
        # a bot started in "allow everything" has no broker: switching to "ask me" must
        # start it, or Claude's commands are refused with no Allow / Deny buttons
        import dataclasses
        from unittest import mock

        from agentbot import approvals
        self.bot.cfg = dataclasses.replace(self.bot.cfg, approvals=False, secrets_path="")
        self.bot.audit = lambda **kw: None
        started = []

        class FakeBroker:
            def __init__(self, tg, timeout):
                started.append(timeout)

            def start(self):
                return self

        with mock.patch.object(approvals, "BROKER", None), \
                mock.patch.object(approvals, "ApprovalBroker", FakeBroker):
            tap(self.bot, "h:perm:all")
            self.assertEqual(started, [])
            tap(self.bot, "h:perm:ask", message_id=11)
            self.assertEqual(len(started), 1)
            self.assertIsInstance(approvals.BROKER, FakeBroker)
            tap(self.bot, "h:perm:ask", message_id=12)       # already running: kept
            self.assertEqual(len(started), 1)

    def test_asking_keeps_a_hand_set_claude_mode(self):
        import dataclasses
        self.bot.cfg = dataclasses.replace(self.bot.cfg, permission_mode="plan")
        self.bot.audit = lambda **kw: None
        tap(self.bot, "h:perm:ask")
        self.assertEqual(self.bot.cfg.permission_mode, "plan")


if __name__ == "__main__":
    unittest.main()


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        projects = []
        for i in range(19):
            p = os.path.realpath(os.path.join(self.tmp.name, f"p{i:02d}"))
            os.mkdir(p)
            projects.append(Project(f"p{i:02d}", p))
        self.bot = fake_app(cfg(tuple(projects), default_backend="claude"))
        self.st = self.bot.store.get(1)
        self.projects = projects

    def tearDown(self):
        self.tmp.cleanup()

    def names(self, markup):
        return [b["text"].replace("✅ ", "") for row in markup["inline_keyboard"] for b in row
                if b["callback_data"].startswith("h:p:")]

    def test_long_lists_are_paged_and_open_on_the_current_project(self):
        self.st.cwd = self.projects[12].path
        _, markup = ui.projects(self.bot, self.st)
        self.assertEqual(self.names(markup), [f"p{i:02d}" for i in range(8, 16)])
        nav = [b["text"] for b in markup["inline_keyboard"][-3]]
        self.assertEqual(nav, ["◀️", "2 / 3", "▶️"])

    def test_paging_buttons_move_between_pages(self):
        tap(self.bot, "h:prj")
        tap(self.bot, "h:pg:2", message_id=11)
        markup = self.bot.tg.edits[-1][3]
        self.assertEqual(self.names(markup), ["p16", "p17", "p18"])
        tap(self.bot, "h:pg:99", message_id=12)              # out of range: last page
        self.assertEqual(self.names(self.bot.tg.edits[-1][3]), ["p16", "p17", "p18"])
        for data in all_data(self.bot.tg.edits[-1][3]):
            self.assertLessEqual(len(data.encode()), 64)
