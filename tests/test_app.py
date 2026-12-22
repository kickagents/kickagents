import dataclasses
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import app, backends, hooks, intake, navigation, oscompat
from agentbot.config import Config, Project
from agentbot.persist import Persist
from agentbot.state import Store

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from fakes import FakeTransport

# a folder that exists on every OS ("/tmp" is not one on Windows)
TMP = "/tmp" if os.name != "nt" else tempfile.gettempdir()


class FakeTG(FakeTransport):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.markup = []
        self.cbq = []
        self.menus = []
        self.deleted = []
        self.edits = []
        self.documents = []

    def send(self, chat_id, text, silent=False, into=None):
        self.sent.append((chat_id, text))
        return False

    def send_markup(self, chat_id, text, markup, html=False):
        self.markup.append((chat_id, text, markup))

    def send_card(self, chat_id, text, markup=None, html=False, silent=True):
        """A message with buttons that may be edited later: recorded with the others."""
        self.markup.append((chat_id, text, markup))
        return 500 + len(self.markup)

    def answer_cbq(self, cbq_id, text=None):
        self.cbq.append((cbq_id, text))

    def set_menu(self, chat_id, commands):
        self.menus.append((chat_id, commands))

    def edit_message(self, chat_id, message_id, text, markup=None, html=False):
        self.edits.append((chat_id, message_id, text, markup))
        return True

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def send_document(self, chat_id, path, caption=""):
        self.documents.append((chat_id, path, caption))
        return True


class FakePersist:
    def save_chat(self, chat_id, st):
        pass


def cfg(projects=(), default_backend="", restrict_to_project=True, menu_commands=()):
    start = projects[0].path if projects else TMP
    return Config(
        bot_token="x", allowed_ids={1}, start_dir=start, home_dir=TMP,
        default_backend=default_backend, permission_mode="acceptEdits",
        allowed_tools="", disallowed_tools="", max_budget_usd="", timeout_sec=0,
        max_prompt_len=8000, stream_flush_sec=3.0, tg_style="", log_path=os.path.join(TMP, "x.log"),
        claude_bin="claude", cursor_bin="cursor-agent", codex_bin="codex", api="https://api/",
        projects=projects, restrict_to_project=restrict_to_project,
        menu_commands=menu_commands,
    )


def fake_app(c):
    bot = app.App.__new__(app.App)
    bot.cfg = c
    bot.tg = FakeTG()
    bot.hooks = hooks.Hooks()
    bot.store = Store(c.start_dir, c.default_backend)
    bot.persist = FakePersist()
    bot._continue_timers = {}
    bot._albums, bot._albums_lock, bot._bursts = {}, threading.Lock(), {}
    bot._run_lock = threading.Lock()
    bot._wizard = app.wizard.Wizard(bot)
    return bot


class CallbackRoutingTests(unittest.TestCase):
    """handle_callback: core buttons first, then Pro's, then the older pickers."""

    def tap(self, bot, data, message_id=5):
        bot.handle_callback({"id": "q", "from": {"id": 1}, "data": data,
                             "message": {"chat": {"id": 1}, "message_id": message_id}})

    def test_core_buttons_come_before_pro_and_pickers_after(self):
        bot = fake_app(cfg())
        seen = []
        for prefix in ("h:", "prj:", "x:"):
            bot.hooks.callbacks[prefix] = lambda a, q, c, s, d, p=prefix: seen.append((p, d))
        self.tap(bot, "h:home")                  # the home panel stays the core's
        self.tap(bot, "prj:abc", message_id=6)   # Pro may take over an older picker
        self.tap(bot, "x:1", message_id=7)
        self.assertEqual(seen, [("prj:", "prj:abc"), ("x:", "x:1")])
        self.assertTrue(bot.tg.edits or bot.tg.markup)       # the panel was drawn

    def test_a_double_tap_acts_once_and_unknown_buttons_are_answered(self):
        bot = fake_app(cfg())
        seen = []
        bot.hooks.callbacks["x:"] = lambda a, q, c, s, d: seen.append(d)
        self.tap(bot, "x:1")
        self.tap(bot, "x:1")                                 # within DOUBLE_TAP_SEC
        self.assertEqual(seen, ["x:1"])
        self.tap(bot, "zz:unknown", message_id=9)
        self.assertEqual(bot.tg.cbq[-1], ("q", None))

    def test_strangers_are_answered_and_ignored(self):
        bot = fake_app(cfg())
        seen = []
        bot.hooks.callbacks["x:"] = lambda *a: seen.append(a)
        bot.handle_callback({"id": "q", "from": {"id": 99}, "data": "x:1",
                             "message": {"chat": {"id": 99}, "message_id": 1}})
        self.assertEqual((seen, bot.tg.cbq), ([], [("q", None)]))


class HelpTests(unittest.TestCase):
    def test_help_uses_clickable_plain_commands(self):
        self.assertIn("/project - choose project", app.HELP)
        self.assertIn("/claude, /cursor, /codex", app.HELP)
        self.assertIn("/stop - deactivate the current agent", app.HELP)
        self.assertNotIn("`/project`", app.HELP)
        self.assertNotIn("`/help`", app.HELP)


class AttachmentMetaTests(unittest.TestCase):
    def test_photo(self):
        meta = app._attachment_meta({"photo": [{"file_id": "s", "file_unique_id": "u1"},
                                               {"file_id": "big", "file_unique_id": "u2"}]})
        self.assertEqual(meta[0], "big")            # largest size
        self.assertTrue(meta[1].endswith(".jpg"))

    def test_document_keeps_name(self):
        meta = app._attachment_meta({"document": {"file_id": "d", "file_name": "report.pdf"}})
        self.assertEqual(meta, ("d", "report.pdf"))

    def test_voice_extension(self):
        meta = app._attachment_meta({"voice": {"file_id": "v", "file_unique_id": "vv"}})
        self.assertEqual(meta[0], "v")
        self.assertTrue(meta[1].endswith(".ogg"))

    def test_none_for_plain_text(self):
        self.assertIsNone(app._attachment_meta({"text": "hi"}))


class ProjectActionTests(unittest.TestCase):
    def test_project_callback_shows_new_resume_without_subfolders(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.makedirs(os.path.join(repo, "src"))
            c = cfg((Project("repo", os.path.realpath(repo)),), default_backend="codex")
            bot = fake_app(c)
            st = bot.store.get(1)
            navigation.send_projects(bot.tg, c, st, 1)
            data = bot.tg.markup[0][2]["inline_keyboard"][0][0]["callback_data"]
            bot.tg.markup.clear()

            bot.handle_callback({"id": "cb1", "from": {"id": 1},
                                 "message": {"chat": {"id": 1}, "message_id": 77},
                                 "data": data})

            _chat_id, _message_id, text, markup = bot.tg.edits[0]
            labels = [button["text"] for button in markup["inline_keyboard"][0]]
            self.assertEqual(labels, ["new"])          # resume (history) is Pro
            self.assertIn("Agent: Codex", text)
            self.assertNotIn("src", text)
            self.assertFalse(bot.tg.deleted)

    def test_action_callback_edits_new_resume_picker(self):
        c = cfg(default_backend="codex")
        bot = fake_app(c)
        st = bot.store.get(1)
        bot._send_project_actions(1, st)

        bot.handle_callback({"id": "cb1", "from": {"id": 1},
                             "message": {"chat": {"id": 1}, "message_id": 77},
                             "data": "act:new"})

        self.assertEqual(bot.tg.edits[0][0:2], (1, 77))
        self.assertIn("New selected", bot.tg.edits[0][2])
        self.assertFalse(bot.tg.deleted)
        self.assertTrue(any("Codex activated" in text for _cid, text in bot.tg.sent))

    def test_inactive_message_in_selected_project_starts_a_session_and_runs(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            c = cfg((Project("repo", os.path.realpath(repo)),), default_backend="codex")
            bot = fake_app(c)
            ran = []
            bot._deliver = lambda chat_id, st, uid, text, metas: ran.append(text)

            bot.handle_message({"chat": {"id": 1, "type": "private"},
                                "from": {"id": 1},
                                "text": "do the task"})

            self.assertEqual(ran, ["do the task"])               # no "tap new and resend"
            self.assertTrue(bot.store.get(1).active)
            self.assertIn("new session", bot.tg.sent[-1][1])

    def test_inactive_message_without_agent_is_kept_until_the_agent_is_picked(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            bot = fake_app(cfg((Project("repo", os.path.realpath(repo)),)))
            ran = []
            bot._deliver = lambda chat_id, st, uid, text, metas: ran.append(text)
            bot.handle_message({"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                                "text": "fix the tests"})
            self.assertEqual(ran, [])
            text, markup = bot.tg.markup[-1][1], bot.tg.markup[-1][2]
            self.assertIn("Task saved", text)
            data = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
            self.assertIn("h:a:claude", data)
            bot.handle_callback({"id": "q", "from": {"id": 1}, "data": "h:a:claude",
                                 "message": {"message_id": 5, "chat": {"id": 1}}})
            for t in list(threading.enumerate()):
                if t.name != "MainThread" and t.daemon:
                    t.join(1)
            self.assertEqual(ran, ["fix the tests"])
            self.assertIsNone(bot.store.get(1).pending_prompt)

    def test_agent_command_in_project_mode_shows_project_actions(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            c = cfg((Project("repo", os.path.realpath(repo)),), default_backend="claude")
            bot = fake_app(c)
            bot.hooks.allows_fn = lambda feature, n: True      # Pro: switching allowed
            st = bot.store.get(1)

            handled = bot.handle_command(1, st, "/codex")

            self.assertTrue(handled)
            self.assertFalse(st.active)
            self.assertEqual(st.backend, "codex")
            # the home panel, not the old message with small new/resume buttons
            _chat_id, text, markup = bot.tg.markup[-1]
            self.assertIn("🏠 kickagents", text)
            self.assertIn("🤖 Agent: Codex", text)
            data = [b.get("callback_data") for row in markup["inline_keyboard"] for b in row]
            self.assertIn("h:new", data)
            self.assertNotIn("act:new", data)
            self.assertFalse(any("activated" in text for _cid, text in bot.tg.sent))

    def test_agent_command_in_free_mode_still_activates(self):
        c = cfg(default_backend="claude")
        bot = fake_app(c)
        bot.hooks.allows_fn = lambda feature, n: True      # Pro: switching allowed
        st = bot.store.get(1)

        handled = bot.handle_command(1, st, "/codex")

        self.assertTrue(handled)
        self.assertTrue(st.active)
        self.assertEqual(st.backend, "codex")
        self.assertTrue(any("Codex activated" in text for _cid, text in bot.tg.sent))


class MenuTests(unittest.TestCase):
    def test_project_mode_inactive_menu_displays_all_help_commands(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            c = cfg((Project("repo", os.path.realpath(repo)),), default_backend="codex")
            bot = fake_app(c)
            st = bot.store.get(1)

            bot.set_menu_for(1, st)

            commands = [item["command"] for _chat_id, menu in bot.tg.menus for item in menu]
            self.assertEqual(commands, ["menu", "new", "cancel", "project", "diag", "license", "help"])

    def test_project_mode_active_menu_displays_all_help_commands(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            c = cfg((Project("repo", os.path.realpath(repo)),), default_backend="codex")
            bot = fake_app(c)
            st = bot.store.get(1)
            st.active = True
            st.backend = "codex"

            bot.set_menu_for(1, st)

            commands = [item["command"] for _chat_id, menu in bot.tg.menus for item in menu]
            self.assertEqual(commands, ["menu", "new", "cancel", "project", "diag", "license", "help"])

    def test_empty_menu_commands_displays_complete_default_menu(self):
        c = cfg(menu_commands=())
        bot = fake_app(c)
        st = bot.store.get(1)

        bot.set_menu_for(1, st)

        commands = [item["command"] for _chat_id, menu in bot.tg.menus for item in menu]
        self.assertEqual(commands, ["menu", "new", "cancel", "project", "diag", "license", "help"])

    def test_menu_commands_config_controls_display_order(self):
        c = cfg(menu_commands=("project", "ls", "cat", "help"))
        bot = fake_app(c)
        st = bot.store.get(1)

        bot.set_menu_for(1, st)

        commands = [item["command"] for _chat_id, menu in bot.tg.menus for item in menu]
        self.assertEqual(commands, ["project", "help"])   # ls/cat are Pro


class PersistRestoreTests(unittest.TestCase):
    def test_restore_preserves_active_mode_without_running_process(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({
                    "chats": {
                        "1": {
                            "cwd": d,
                            "backend": "codex",
                            "session": "sess-1",
                            "active": True,
                            "claude_model": "",
                            "cursor_model": "",
                            "codex_model": "",
                            "codex_effort": "xhigh",
                        },
                    },
                    "inflight": {},
                }, f)
            store = Store(d)

            Persist(path).restore(store)

            st = store.get(1)
            self.assertTrue(st.active)
            self.assertTrue(st.backend_chosen)
            self.assertEqual(st.backend, "codex")
            self.assertEqual(st.codex_effort, "xhigh")
            self.assertFalse(st.running)
            self.assertIsNone(st.proc)


class AuthRecoveryTests(unittest.TestCase):
    def test_auth_error_markers(self):
        from agentbot import backends as b
        self.assertTrue(b.is_auth_error(
            "Error: Authentication required. Please run 'agent login' first, "
            "or set CURSOR_API_KEY environment variable."))
        self.assertTrue(b.is_auth_error("", "401 Unauthorized"))
        self.assertFalse(b.is_auth_error("here is your final answer"))


class AuthCodePasteTests(unittest.TestCase):
    def test_claude_auth_status_parses_json(self):
        b = backends.get("claude")
        done = mock.Mock(stdout='{"loggedIn": true, "email": "me@x.io"}', stderr="", returncode=0)
        with mock.patch.object(backends.subprocess, "run", return_value=done):
            ok, text = b.auth_status(cfg())
        self.assertTrue(ok)
        self.assertIn("me@x.io", text)


class CodexAuthTests(unittest.TestCase):
    def test_codex_uses_device_auth_login(self):
        b = backends.get("codex")
        self.assertEqual(b.login_argv(cfg()), ["codex", "login", "--device-auth"])

    def test_codex_auth_status_reads_login_status(self):
        b = backends.get("codex")
        ok_run = mock.Mock(stdout="Logged in using ChatGPT", stderr="", returncode=0)
        with mock.patch.object(backends.subprocess, "run", return_value=ok_run):
            ok, text = b.auth_status(cfg())
        self.assertTrue(ok)
        self.assertIn("Logged in", text)

        bad = mock.Mock(stdout="Not logged in", stderr="", returncode=1)
        with mock.patch.object(backends.subprocess, "run", return_value=bad):
            ok2, _ = b.auth_status(cfg())
        self.assertFalse(ok2)


class AttachmentSaveTests(unittest.TestCase):
    """N7 (Windows file names) and N8 (over 20 MB) when an attachment is saved."""

    def _bot(self, download):
        bot = fake_app(cfg(restrict_to_project=False))
        bot.tg.download = download
        spawned = []
        bot._spawn = lambda chat_id, st, user_id, prompt: spawned.append(prompt)
        return bot, spawned

    def test_windows_names_are_made_safe(self):
        saved = []

        def download(file_id, dest):
            saved.append(os.path.basename(dest))
            return True
        bot, spawned = self._bot(download)
        st = bot.store.get(1)
        st.running = True
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}), \
                mock.patch.object(oscompat, "IS_WINDOWS", True):
            bot._deliver(1, st, 1, "", [("f1", 'What?.pdf'), ("f2", 'a|b:c*"<>.txt'),
                                        ("f3", "CON.txt")])
        self.assertEqual(saved, ["What_.pdf", "a_b_c____.txt", "_CON.txt"])
        self.assertEqual(len(spawned), 1)

    def test_safe_filename_per_os(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertEqual(oscompat.safe_filename("What?.pdf"), "What?.pdf")
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            self.assertEqual(oscompat.safe_filename("x\x01y. "), "x_y")
            self.assertEqual(oscompat.safe_filename("nul"), "_nul")
            self.assertEqual(oscompat.safe_filename("console.txt"), "console.txt")
            self.assertEqual(oscompat.safe_filename("..."), "")

    def test_over_20_mb_says_why(self):
        from agentbot import telegram

        def download(file_id, dest):
            raise telegram.FileTooBig()
        bot, spawned = self._bot(download)
        st = bot.store.get(1)
        st.running = True
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            bot._deliver(1, st, 1, "read it", [("f1", "big.log")])
        texts = [t for _c, t in bot.tg.sent]
        self.assertEqual(len(texts), 1)
        self.assertIn("big.log", texts[0])
        self.assertIn("up to 20 MB", texts[0])
        self.assertFalse(st.running)
        self.assertEqual(spawned, [])

    def test_one_too_big_among_others_still_runs(self):
        from agentbot import telegram

        def download(file_id, dest):
            if file_id == "big":
                raise telegram.FileTooBig()
            return True
        bot, spawned = self._bot(download)
        st = bot.store.get(1)
        st.running = True
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            bot._deliver(1, st, 1, "", [("big", "big.mp4"), ("ok", "a.txt")])
        self.assertEqual(len(spawned), 1)
        self.assertTrue(any("20 MB" in t for _c, t in bot.tg.sent))


class OneRequestPerChatTests(unittest.TestCase):
    """A message that arrives while an attachment is still downloading must not start a
    second agent on the same session (the album/long-message timers and the poll loop race)."""

    def _doc(self, caption=""):
        return {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "message_id": 5,
                "document": {"file_id": "f1", "file_name": "a.txt"}, "caption": caption}

    def _bot(self, release):
        bot = fake_app(cfg(restrict_to_project=False))
        bot.store.get(1).active = True
        started = threading.Event()

        def slow_download(file_id, dest):
            started.set()
            release.wait(5)
            return True
        bot.tg.download = slow_download
        spawned = []
        bot._spawn = lambda chat_id, st, user_id, prompt: spawned.append(prompt)
        return bot, started, spawned

    @staticmethod
    def _until(cond, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not cond():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def test_message_during_download_is_told_to_wait(self):
        release = threading.Event()
        bot, started, spawned = self._bot(release)
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            t = threading.Thread(target=bot.handle_message, args=(self._doc("read it"),))
            t.start()
            self.assertTrue(started.wait(5))
            bot.handle_message({"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                                "message_id": 6, "text": "and this"})
            release.set()
            t.join(5)
            # the download runs on its own thread: wait for it before HOME goes away
            self.assertTrue(self._until(lambda: spawned), "the first message never started")
        self.assertEqual(len(spawned), 1)
        self.assertIn("read it", spawned[0])
        self.assertTrue(any("already running" in text for _, text in bot.tg.sent))

    def test_cancel_during_download_starts_nothing(self):
        release = threading.Event()
        bot, started, spawned = self._bot(release)
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            t = threading.Thread(target=bot.handle_message, args=(self._doc("read it"),))
            t.start()
            self.assertTrue(started.wait(5))
            bot.handle_message({"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                                "message_id": 6, "text": "/cancel"})
            release.set()
            t.join(5)
            self.assertTrue(self._until(lambda: not bot.store.get(1).running))
        self.assertEqual(spawned, [])
        self.assertFalse(bot.store.get(1).running)


class AlbumTests(unittest.TestCase):
    def _msg(self, uid, caption=""):
        m = {"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
             "media_group_id": "g1",
             "photo": [{"file_id": f"id-{uid}", "file_unique_id": uid}]}
        if caption:
            m["caption"] = caption
        return m

    def test_album_becomes_one_turn_with_every_file(self):
        bot = fake_app(cfg(restrict_to_project=False))
        bot._albums, bot._albums_lock = {}, threading.Lock()
        bot._run_lock = threading.Lock()
        st = bot.store.get(1)
        st.active = True
        bot.tg.download = lambda file_id, dest: True
        spawned = []
        bot._spawn = lambda chat_id, st, user_id, prompt: spawned.append(prompt)
        with tempfile.TemporaryDirectory() as home, \
             mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}), \
             mock.patch.object(intake, "ALBUM_WINDOW_SEC", 0.05):
            for i, cap in enumerate(["", "compare these", ""]):
                bot.handle_message(self._msg(f"u{i}", cap))
            time.sleep(0.3)

        self.assertEqual(len(spawned), 1)                    # one turn, not three
        self.assertTrue(spawned[0].startswith("compare these"))
        self.assertEqual(spawned[0].count("[Attached file saved at:"), 3)
        self.assertIn("Saved 3 files", bot.tg.sent[-1][1])


class SplitTextTests(unittest.TestCase):
    def _bot(self):
        bot = fake_app(cfg(restrict_to_project=False))
        bot._albums_lock, bot._bursts = threading.Lock(), {}
        bot._run_lock = threading.Lock()
        st = bot.store.get(1)
        st.active = True
        spawned = []
        bot._spawn = lambda chat_id, st, user_id, prompt: spawned.append(prompt)
        return bot, st, spawned

    @staticmethod
    def _msg(text):
        return {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "text": text}

    def test_long_message_split_by_telegram_is_one_turn(self):
        bot, _st, spawned = self._bot()
        parts = ["a" * 3600, "b" * 3600, "tail"]
        with mock.patch.object(intake, "SPLIT_WINDOW_SEC", 0.05):
            for part in parts:
                bot.handle_message(self._msg(part))
            time.sleep(0.3)
        self.assertEqual(spawned, ["\n".join(parts)])
        self.assertIn("Joined 3 parts", bot.tg.sent[-1][1])

    def test_short_message_is_not_delayed(self):
        bot, _st, spawned = self._bot()
        bot.handle_message(self._msg("hello"))
        self.assertEqual(spawned, ["hello"])

    def test_joined_text_respects_the_prompt_limit(self):
        bot, _st, spawned = self._bot()
        bot.cfg = dataclasses.replace(bot.cfg, max_prompt_len=5000)
        with mock.patch.object(intake, "SPLIT_WINDOW_SEC", 0.05):
            bot.handle_message(self._msg("a" * 4000))
            bot.handle_message(self._msg("b" * 4000))
            time.sleep(0.3)
        self.assertEqual(spawned, [])
        self.assertIn("too long", bot.tg.sent[-1][1])


if __name__ == "__main__":
    unittest.main()


class StartupNoticeTests(unittest.TestCase):
    def test_free_navigation_warns_every_allowed_chat(self):
        bot = fake_app(cfg(restrict_to_project=False))
        bot._startup_notices()
        self.assertEqual(len(bot.tg.sent), 1)
        self.assertEqual(bot.tg.sent[0][0], 1)
        self.assertIn("Free navigation is ON", bot.tg.sent[0][1])

    def test_restricted_bot_starts_silently(self):
        bot = fake_app(cfg(restrict_to_project=True))
        bot._startup_notices()
        self.assertEqual(bot.tg.sent, [])


class EditionLimitTests(unittest.TestCase):
    def _projects(self, d, n):
        out = []
        for i in range(n):
            path = os.path.join(d, f"p{i}")
            os.mkdir(path)
            out.append(Project(f"p{i}", os.path.realpath(path)))
        return tuple(out)

    def test_free_edition_keeps_first_two_projects_and_says_so(self):
        with tempfile.TemporaryDirectory() as d:
            bot = fake_app(cfg(self._projects(d, 3)))
            bot._project_notice = ""
            bot._limit_projects()
            self.assertEqual([p.name for p in bot.cfg.projects], ["p0", "p1"])
            bot._startup_notices()
            self.assertTrue(any("2 of 3 projects" in t for _c, t in bot.tg.sent))

    def test_pro_keeps_every_project(self):
        with tempfile.TemporaryDirectory() as d:
            bot = fake_app(cfg(self._projects(d, 5)))
            bot.hooks.allows_fn = lambda feature, n: True
            bot._project_notice = ""
            bot._limit_projects()
            self.assertEqual(len(bot.cfg.projects), 5)
            self.assertEqual(bot._project_notice, "")

    def test_free_edition_first_agent_pick_is_allowed(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        self.assertTrue(bot.handle_command(1, st, "/codex"))
        self.assertEqual(st.backend, "codex")
        self.assertTrue(st.active)

    def test_free_edition_blocks_switching_agents(self):
        bot = fake_app(cfg(default_backend="claude"))
        st = bot.store.get(1)
        self.assertTrue(bot.handle_command(1, st, "/codex"))
        self.assertNotEqual(st.backend, "codex")
        self.assertTrue(any("Switching agents is Pro" in t for _c, t in bot.tg.sent))

    def test_free_edition_blocks_switching_via_button(self):
        bot = fake_app(cfg(default_backend="claude"))
        st = bot.store.get(1)
        bot.handle_callback({"id": "cb", "from": {"id": 1},
                             "message": {"chat": {"id": 1}, "message_id": 5},
                             "data": "bck:cursor"})
        self.assertNotEqual(st.backend, "cursor")
        self.assertIn(("cb", "Switching agents is Pro"), bot.tg.cbq)


class FreeEditionRecoveryTests(unittest.TestCase):
    """Without Pro the bot explains what to do; it never offers Pro-only buttons."""

    def test_limit_notice_names_the_reset_without_upselling(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        st.limit_reset_epoch = time.time() + 3600
        bot._limit_notice(1, st)
        text = bot.tg.sent[-1][1]
        self.assertIn("Usage limit reached", text)
        self.assertIn("resets in", text)
        self.assertNotIn("Pro", text)                # no upsell inside an error
        self.assertEqual(bot.tg.markup, [])

    def test_login_notice_tells_the_cli_command(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        st.backend = "codex"
        bot._login_notice(1, st)
        self.assertIn("codex login --device-auth", bot.tg.sent[-1][1])
        self.assertEqual(bot.tg.markup, [])

    def test_pro_commands_are_unknown_in_free_edition(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        for cmd in ("/continue", "/login", "/bg"):
            self.assertFalse(bot.handle_command(1, st, cmd), cmd)


class HookDispatchTests(unittest.TestCase):
    def test_pro_command_and_callback_are_dispatched(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        calls = []
        bot.hooks.commands["/x"] = lambda app, cid, s, arg: calls.append(("cmd", arg))
        bot.hooks.callbacks["x:"] = lambda app, cbq, cid, s, data: calls.append(("cb", data))
        self.assertTrue(bot.handle_command(1, st, "/x hello"))
        bot.handle_callback({"id": "c", "from": {"id": 1},
                             "message": {"chat": {"id": 1}, "message_id": 2}, "data": "x:go"})
        self.assertEqual(calls, [("cmd", "hello"), ("cb", "x:go")])

    def test_pro_registered_command_shows_in_menu(self):
        bot = fake_app(cfg())
        bot.hooks.commands["/bg"] = lambda *a: None
        bot.set_menu_for(1, bot.store.get(1))
        commands = [item["command"] for _c, menu in bot.tg.menus for item in menu]
        self.assertIn("bg", commands)
        self.assertNotIn("login", commands)

    def test_consumed_text_does_not_reach_the_agent(self):
        bot = fake_app(cfg())
        bot.hooks.on("text", lambda app, cid, s, text: text == "ABC-123")
        with mock.patch.object(bot, "_spawn") as spawn:
            bot.handle_message({"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                                "text": "ABC-123"})
        spawn.assert_not_called()


class FreeEditionStartupTests(unittest.TestCase):
    """The real App, built without Pro on the path, is the free edition."""

    def _real_app(self, d, **kw):
        repo = os.path.join(d, "repo")
        os.makedirs(repo, exist_ok=True)
        base = cfg((Project("repo", os.path.realpath(repo)),), **kw)
        c = dataclasses.replace(base, log_path=os.path.join(d, "audit.log"))
        with mock.patch.object(hooks, "load_pro", return_value=None):
            return app.App(c)

    def test_real_app_without_pro_is_free_edition(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._real_app(d)
            self.assertEqual(bot.hooks.edition, "free")
            self.assertEqual(bot.tg.text_transforms, [])
            self.assertIn("Free edition", bot._help_text())
            self.assertNotIn("/resume", bot._help_text())

    def test_free_navigation_falls_back_to_projects_without_pro(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._real_app(d, restrict_to_project=False)
            self.assertTrue(bot.cfg.restrict_to_project)

    def test_free_navigation_without_projects_refuses_without_pro(self):
        bot = fake_app(cfg(restrict_to_project=False))
        with self.assertRaises(SystemExit) as ctx:
            bot._limit_free_navigation()
        self.assertIn("Pro feature", str(ctx.exception.code))

    def test_model_picked_under_pro_is_ignored_in_free_edition(self):
        bot = fake_app(cfg())
        st = bot.store.get(1)
        st.set_model("claude", "opus")
        st.set_effort("claude", "high")
        bot._normalize_restored_state()
        self.assertEqual(st.model_for("claude"), "")
        self.assertEqual(st.effort_for("claude"), "")


class LoginCodeHookTests(unittest.TestCase):
    def test_text_hook_sees_the_incoming_message_id(self):
        bot = fake_app(cfg(restrict_to_project=False))
        seen = []

        def consume(app_, chat_id, st, text):
            seen.append((text, st.incoming_message_id))
            return True
        bot.hooks.on("text", consume)
        bot._spawn = mock.Mock()
        bot.handle_message({"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                            "message_id": 77, "text": "code-123"})
        self.assertEqual(seen, [("code-123", 77)])
        bot._spawn.assert_not_called()

    def test_incoming_message_id_is_not_persisted(self):
        from agentbot import persist
        self.assertNotIn("incoming_message_id", persist._FIELDS)
        self.assertNotIn("awaiting_auth_code", persist._FIELDS)

    def test_delete_message_is_best_effort(self):
        from agentbot.telegram import Telegram
        tg = Telegram(cfg())
        calls = []
        tg.call = lambda method, params, timeout=65: calls.append((method, params)) or {"ok": True}
        self.assertTrue(tg.delete_message(1, 5))
        self.assertEqual(calls, [("deleteMessage", {"chat_id": 1, "message_id": 5})])
        self.assertFalse(tg.delete_message(1, 0))

        def fail(method, params, timeout=65):
            raise OSError("HTTP 400")
        tg.call = fail
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertFalse(tg.delete_message(1, 5))


class TextTransformTests(unittest.TestCase):
    def test_send_applies_transforms_and_survives_a_broken_one(self):
        from agentbot.telegram import Telegram
        tg = Telegram(cfg())
        sent = []
        tg._raw_send = lambda chat_id, html, mode: sent.append(html) or True

        def boom(text):
            raise RuntimeError("bad transform")
        tg.text_transforms = [lambda t: t.upper(), boom]
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            tg.send(1, "hello")
        self.assertEqual(sent, ["HELLO"])


class ClaimWhileStoppingTests(unittest.TestCase):
    """A stopped request says "Stopped" a moment before it releases the chat."""

    def setUp(self):
        self.bot = fake_app(cfg())
        self.st = self.bot.store.get(1)

    def test_a_message_right_after_stop_waits_for_the_release(self):
        self.st.running, self.st.cancelled = True, True

        def release():
            time.sleep(0.2)
            self.st.running = False
        threading.Thread(target=release).start()
        self.assertTrue(self.bot._claim(1, self.st))
        self.assertTrue(self.st.running)
        self.assertFalse(self.st.cancelled)
        self.assertFalse(any("already running" in t for _, t in self.bot.tg.sent))

    def test_a_running_request_is_refused_at_once(self):
        self.st.running, self.st.cancelled = True, False
        started = time.monotonic()
        self.assertFalse(self.bot._claim(1, self.st))
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(any("already running" in t for _, t in self.bot.tg.sent))

    def test_a_stop_that_never_ends_is_refused_after_the_grace(self):
        self.st.running, self.st.cancelled = True, True
        with mock.patch.object(intake, "STOPPING_GRACE_SEC", 0.2):
            self.assertFalse(self.bot._claim(1, self.st))
        self.assertTrue(any("already running" in t for _, t in self.bot.tg.sent))
