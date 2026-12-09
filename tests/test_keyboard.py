"""Quick buttons under the text field (agentbot/keyboard.py) and the folder controls on the
home panel (free navigation toggle, folder shortcuts)."""

import dataclasses
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentbot import keyboard, ui  # noqa: E402
from agentbot.config import Project  # noqa: E402
from test_app import cfg, fake_app  # noqa: E402


def calls_tg(bot):
    bot.tg.calls = []

    def send_keyboard(chat_id, text, markup):
        bot.tg.calls.append(("sendMessage", {"chat_id": chat_id, "text": text,
                                             "disable_notification": True,
                                             "reply_markup": json.dumps(markup)}))
        return True
    bot.tg.send_keyboard = send_keyboard
    return bot.tg.calls


def all_data(markup):
    return [b.get("callback_data") for row in markup["inline_keyboard"] for b in row]


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = os.path.realpath(self.tmp.name)
        self.bot = fake_app(cfg((Project("api", p),), default_backend="claude"))
        self.st = self.bot.store.get(1)
        self.calls = calls_tg(self.bot)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sent_once_per_layout_and_resent_when_it_changes(self):
        self.assertTrue(keyboard.ensure(self.bot, 1, self.st))
        self.assertFalse(keyboard.ensure(self.bot, 1, self.st))
        method, params = self.calls[0]
        markup = json.loads(params["reply_markup"])
        self.assertTrue(markup["is_persistent"] and markup["resize_keyboard"])
        labels = [b["text"] for row in markup["keyboard"] for b in row]
        self.assertEqual(labels, ["🏠 Menu", "🆕 New session", "📁 Projects", "⏹ Stop"])
        self.assertTrue(params["disable_notification"])
        self.bot.hooks.commands["/cd"] = lambda *a: None          # Pro: folders instead
        self.assertTrue(keyboard.ensure(self.bot, 1, self.st))
        labels = [b["text"] for row in json.loads(self.calls[-1][1]["reply_markup"])["keyboard"]
                  for b in row]
        self.assertIn("📂 Folders", labels)

    def test_can_be_turned_off(self):
        self.bot.cfg = dataclasses.replace(self.bot.cfg, keyboard=False)
        self.assertFalse(keyboard.ensure(self.bot, 1, self.st))
        self.assertEqual(self.calls, [])

    def test_only_exact_labels_are_buttons(self):
        self.assertEqual(keyboard.command_for(self.bot, "⏹ Stop"), "/cancel")
        self.assertEqual(keyboard.command_for(self.bot, " 🏠 Menu "), "/menu")
        self.assertIsNone(keyboard.command_for(self.bot, "🏠 Menu please"))
        self.assertIsNone(keyboard.command_for(self.bot, "stop"))
        # an old keyboard with Folders after Pro ended opens projects instead
        self.assertEqual(keyboard.command_for(self.bot, "📂 Folders"), "/project")
        self.bot.hooks.commands["/cd"] = lambda *a: None
        self.assertEqual(keyboard.command_for(self.bot, "📂 Folders"), "/cd")

    def test_start_shows_the_buttons_and_the_panel(self):
        self.bot.handle_command(1, self.st, "/start")
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertIn("keyboard", json.loads(self.calls[0][1]["reply_markup"]))
        self.assertIn("🏠 kickagents", self.bot.tg.markup[-1][1])
        self.bot.handle_command(1, self.st, "/start")           # /start always re-sends
        self.assertEqual(len(self.calls), 2)
        self.bot.handle_command(1, self.st, "/menu")            # /menu only when missing
        self.assertEqual(len(self.calls), 2)


class FolderControlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proj = os.path.realpath(os.path.join(self.tmp.name, "api"))
        os.mkdir(self.proj)
        self.secrets = os.path.join(self.tmp.name, "secrets.env")
        with open(self.secrets, "w") as f:
            f.write("export TG_BOT_TOKEN=x\n")
        c = dataclasses.replace(cfg((Project("api", self.proj),), default_backend="claude"),
                                secrets_path=self.secrets)
        self.bot = fake_app(c)
        self.bot.audit = lambda **kw: None
        self.st = self.bot.store.get(1)

    def tearDown(self):
        self.tmp.cleanup()

    def tap(self, data, mid=10):
        self.bot.handle_callback({"id": f"q{len(self.bot.tg.cbq)}", "from": {"id": 1},
                                  "data": data,
                                  "message": {"message_id": mid, "chat": {"id": 1}}})

    def test_free_edition_shows_folders_locked(self):
        _, markup = ui.home(self.bot, self.st)
        self.assertIn("h:pro", all_data(markup))
        self.assertNotIn("h:cmd:cd", all_data(markup))
        _, markup = ui.navigation_screen(self.bot, self.st)
        self.assertEqual(all_data(markup)[0], "h:pro")
        self.tap("h:nav:on")
        self.assertTrue(self.bot.cfg.restrict_to_project)       # refused without Pro
        self.assertEqual(self.bot.tg.cbq[-1][1], "This is a Pro feature")

    def test_pro_opens_all_folders_saves_it_and_closes_them_again(self):
        self.bot.hooks.commands["/cd"] = lambda *a: None
        self.bot.hooks.commands["/ls"] = lambda *a: None
        self.bot.hooks.allows = lambda what, n: True
        _, markup = ui.home(self.bot, self.st)
        self.assertIn("h:cmd:cd", all_data(markup))
        self.assertIn("h:cmd:ls", all_data(markup))
        self.tap("h:nav:on")
        self.assertFalse(self.bot.cfg.restrict_to_project)
        with open(self.secrets) as f:
            self.assertIn("TG_AGENT_FREE_NAVIGATION", f.read())
        self.st.cwd = os.path.dirname(self.proj)                # wandered above the project
        self.tap("h:nav:off", mid=11)
        self.assertTrue(self.bot.cfg.restrict_to_project)
        self.assertEqual(self.st.cwd, self.proj)                # back inside a project
        with open(self.secrets) as f:
            self.assertNotIn("TG_AGENT_FREE_NAVIGATION", f.read())

    def test_folder_shortcut_runs_the_pro_command(self):
        called = []
        self.bot.hooks.commands["/cd"] = lambda app, chat_id, st, arg: called.append(chat_id)
        self.tap("h:cmd:cd")
        self.assertEqual(called, [1])

    def test_menu_lists_folder_commands_only_with_pro(self):
        from agentbot.menus import _command_menu
        names = [c["command"] for c in _command_menu(self.bot.cfg, {})]
        self.assertNotIn("cd", names)
        names = [c["command"] for c in _command_menu(self.bot.cfg, {"/cd": 1, "/ls": 1})]
        self.assertLess(names.index("project"), names.index("cd"))
        self.assertIn("ls", names)


if __name__ == "__main__":
    unittest.main()


class RepoOrderTests(unittest.TestCase):
    def test_recently_worked_on_repositories_come_first(self):
        from agentbot import wizard
        with tempfile.TemporaryDirectory() as home:
            for name, age in (("old", 9000), ("fresh", 10), ("mid", 500)):
                git = os.path.join(home, "work", name, ".git")
                os.makedirs(os.path.join(git, "logs"))
                for f in ("index", os.path.join("logs", "HEAD")):
                    path = os.path.join(git, f)
                    open(path, "w").close()
                    t = 1_700_000_000 - age
                    os.utime(path, (t, t))
                os.utime(git, (1_700_000_000, 1_700_000_000))   # the folder itself: newest
            names = [os.path.basename(p) for p in wizard.find_repos(home)]
            self.assertEqual(names, ["fresh", "mid", "old"])
