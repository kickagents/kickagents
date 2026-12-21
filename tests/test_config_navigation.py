import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from logcapture import bot_logs

from agentbot import navigation
from agentbot.config import Config, Project


class FakeTG:
    def __init__(self):
        self.sent = []
        self.markup = []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))

    def send_markup(self, chat_id, text, markup):
        self.markup.append((chat_id, text, markup))


def cfg(projects=(), restrict_to_project=True):
    start = projects[0].path if projects else "/tmp"
    return Config(
        bot_token="x", allowed_ids={1}, start_dir=start, home_dir="/tmp",
        default_backend="", permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=3.0,
        tg_style="", log_path="/tmp/x.log", claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex",
        api="https://api/", projects=projects, restrict_to_project=restrict_to_project,
    )


class ConfigEnvTests(unittest.TestCase):
    def test_hidden_names_default_and_override(self):
        base = {"TG_BOT_TOKEN": "t", "TG_ALLOWED_USER_IDS": "1", "TG_AGENT_FREE_NAVIGATION": "1"}
        cases = ((None, (".git", ".DS_Store", "__pycache__", "node_modules")),
                 (".* , build", (".*", "build")), ("", ()))
        for raw, want in cases:
            env = dict(base, **({} if raw is None else {"TG_AGENT_HIDE": raw}))
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("sys.stderr", io.StringIO()):
                loaded = Config.from_env()
            self.assertEqual(loaded.hide, want, raw)
        c = cfg()
        self.assertTrue(navigation.is_hidden(c, ".git"))
        self.assertFalse(navigation.is_hidden(c, ".github"))
        c.hide = (".*",)
        self.assertTrue(navigation.is_hidden(c, ".github"))

    def test_numbers_are_read_and_a_bad_one_stops_with_a_clear_message(self):
        base = {"TG_BOT_TOKEN": "t", "TG_ALLOWED_USER_IDS": "1", "TG_AGENT_FREE_NAVIGATION": "1"}
        good = {"TG_AGENT_TIMEOUT_SEC": "90", "TGCLAUDE_MAX_PROMPT_LEN": "100",
                "TG_AGENT_STREAM_FLUSH_SEC": "1.5", "TG_AGENT_APPROVAL_TIMEOUT_SEC": ""}
        with mock.patch.dict(os.environ, dict(base, **good), clear=True), \
                mock.patch("sys.stderr", io.StringIO()):
            c = Config.from_env()
        self.assertEqual((c.timeout_sec, c.max_prompt_len, c.stream_flush_sec,
                          c.approval_timeout_sec), (90, 100, 1.5, 600))
        for name, raw, kind in (("TG_AGENT_TIMEOUT_SEC", "ten", "a whole number"),
                                ("TG_AGENT_MAX_PROMPT_LEN", "1.5", "a whole number"),
                                ("TG_AGENT_STREAM_FLUSH_SEC", "fast", "a number"),
                                ("TG_AGENT_APPROVAL_TIMEOUT_SEC", "10m", "a whole number")):
            with mock.patch.dict(os.environ, dict(base, **{name: raw}), clear=True), \
                    mock.patch("sys.stderr", io.StringIO()), \
                    self.assertRaises(SystemExit) as stop:
                Config.from_env()
            self.assertEqual(str(stop.exception), f"[fatal] {name} must be {kind}, not {raw!r}")

    def test_default_claude_style_is_neutral_formatting_and_env_replaces_it(self):
        base = {"TG_BOT_TOKEN": "t", "TG_ALLOWED_USER_IDS": "1", "TG_AGENT_FREE_NAVIGATION": "1"}
        for extra, want in (({}, None), ({"TG_AGENT_CLAUDE_TG_STYLE": "Be brief."}, "Be brief."),
                            ({"TG_AGENT_CLAUDE_TG_STYLE": ""}, ""),
                            ({"TGCLAUDE_TG_STYLE": "legacy"}, "legacy")):
            with mock.patch.dict(os.environ, dict(base, **extra), clear=True), \
                    mock.patch("sys.stderr", io.StringIO()):
                style = Config.from_env().tg_style
            if want is not None:
                self.assertEqual(style, want)
                continue
            self.assertIn("Telegram", style)
            self.assertIn("language tag", style)
            # formatting only: no review persona, severity legend or one language's example
            for persona in ("Blocker", "Nit", "Praise", "severit", "java", "review"):
                self.assertNotIn(persona, style)

    def test_new_env_names_override_legacy_names(self):
        with tempfile.TemporaryDirectory() as d:
            one = os.path.join(d, "one")
            two = os.path.join(d, "two")
            os.mkdir(one)
            os.mkdir(two)
            env = {
                "TG_BOT_TOKEN": "token",
                "TG_ALLOWED_USER_IDS": "1",
                "TGCLAUDE_BASE_DIR": "/legacy",
                "TG_AGENT_BASE_DIR": d,
                "TG_AGENT_PROJECTS": f"one={one};two={two}",
                "TG_AGENT_CODEX_BIN": "new-codex",
                "TGCLAUDE_CODEX_BIN": "old-codex",
                "TG_AGENT_DEFAULT_AGENT": "codex",
                "TG_AGENT_MENU_COMMANDS": "",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                loaded = Config.from_env()

        self.assertEqual(loaded.start_dir, os.path.realpath(one))
        self.assertEqual([p.name for p in loaded.projects], ["one", "two"])
        self.assertEqual(loaded.codex_bin, "new-codex")
        self.assertEqual(loaded.default_backend, "codex")
        self.assertTrue(loaded.restrict_to_project)
        self.assertEqual(loaded.menu_commands, ())

    def test_restrict_to_project_env_can_disable_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.mkdir(repo)
            env = {
                "TG_BOT_TOKEN": "token",
                "TG_ALLOWED_USER_IDS": "1",
                "TG_AGENT_PROJECTS": f"repo={repo}",
                "TG_AGENT_RESTRICT_TO_PROJECT": "0",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                loaded = Config.from_env()

        self.assertFalse(loaded.restrict_to_project)

    def test_menu_commands_env_sets_preferred_order(self):
        env = {
            "TG_BOT_TOKEN": "token",
            "TG_ALLOWED_USER_IDS": "1",
            "TG_AGENT_MENU_COMMANDS": "/project, /ls cat;stop help /ls",
            "TG_AGENT_FREE_NAVIGATION": "1",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            loaded = Config.from_env()

        self.assertEqual(loaded.menu_commands, ("project", "ls", "cat", "stop", "help"))

    def test_scrub_secret_env_removes_only_bot_secrets(self):
        from agentbot.config import scrub_secret_env
        env = {"TG_BOT_TOKEN": "1:x", "TG_AGENT_SETUP_CODE": "c", "OPENAI_API_KEY": "k", "PATH": "/bin"}
        scrub_secret_env(env)
        self.assertEqual(env, {"OPENAI_API_KEY": "k", "PATH": "/bin"})

    def test_api_base_defaults_to_telegram_and_can_point_elsewhere(self):
        env = {"TG_BOT_TOKEN": "123:abc", "TG_ALLOWED_USER_IDS": "1", "TG_AGENT_FREE_NAVIGATION": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            loaded = Config.from_env()
        self.assertEqual(loaded.api, "https://api.telegram.org/bot123:abc/")
        env["TG_AGENT_API_BASE"] = "http://127.0.0.1:8081/"
        with mock.patch.dict(os.environ, env, clear=True):
            loaded = Config.from_env()
        self.assertEqual(loaded.api, "http://127.0.0.1:8081/bot123:abc/")
        from agentbot.telegram import Telegram
        self.assertEqual(Telegram(loaded).file_api, "http://127.0.0.1:8081/file/bot123:abc/")


class ProjectEscapeTests(unittest.TestCase):
    def test_symlink_and_dotdot_out_of_a_project_are_refused(self):
        from agentbot import navigation
        from agentbot.config import Project
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            repo, secret = os.path.join(d, "repo"), os.path.join(d, "secret")
            os.makedirs(repo)
            os.makedirs(secret)
            os.symlink(secret, os.path.join(repo, "link"))
            c = Config(bot_token="t", allowed_ids={1}, start_dir=repo, home_dir=d, default_backend="",
                       permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
                       max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=3.0,
                       tg_style="", log_path=os.path.join(d, "x.log"), claude_bin="claude",
                       cursor_bin="cursor-agent", codex_bin="codex",
                       projects=(Project("repo", repo),), restrict_to_project=True)
            self.assertTrue(navigation.is_allowed_path(c, os.path.join(repo, "a.py")))
            self.assertFalse(navigation.is_allowed_path(c, os.path.join(repo, "link", "key.pem")))
            self.assertFalse(navigation.is_allowed_path(c, os.path.join(repo, "..", "secret")))
            self.assertFalse(navigation.is_allowed_path(c, d + "/repo-other"))


class ProjectBoundaryTests(unittest.TestCase):
    def test_allowlist_accepts_project_and_subdirs_only(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            other = os.path.join(d, "other")
            os.makedirs(os.path.join(repo, "src"))
            os.mkdir(other)
            c = cfg((Project("repo", os.path.realpath(repo)),))
            self.assertTrue(navigation.is_allowed_path(c, os.path.join(repo, "src")))
            self.assertFalse(navigation.is_allowed_path(c, other))
            self.assertFalse(navigation.is_allowed_path(c, d))


class SafeDefaultTests(unittest.TestCase):
    """No project list means no access: free navigation is an explicit opt-in."""

    def setUp(self):
        bot_logs(self)

    def test_no_projects_starts_in_setup_mode_with_nothing_allowed(self):
        env = {"TG_BOT_TOKEN": "token", "TG_ALLOWED_USER_IDS": "1"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            loaded = Config.from_env()
        self.assertTrue(loaded.restrict_to_project)
        self.assertEqual(loaded.projects, ())
        self.assertIn("/setup", out.getvalue())
        self.assertFalse(navigation.is_allowed_path(loaded, os.path.expanduser("~")))

    def test_free_navigation_flag_allows_start_without_projects(self):
        env = {"TG_BOT_TOKEN": "token", "TG_ALLOWED_USER_IDS": "1",
               "TG_AGENT_FREE_NAVIGATION": "1"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            loaded = Config.from_env()
        self.assertFalse(loaded.restrict_to_project)
        self.assertIn("Free navigation is ON", err.getvalue())

    def test_legacy_restrict_flag_still_opts_in(self):
        env = {"TG_BOT_TOKEN": "token", "TG_ALLOWED_USER_IDS": "1",
               "TG_AGENT_RESTRICT_TO_PROJECT": "0"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            loaded = Config.from_env()
        self.assertFalse(loaded.restrict_to_project)

    def test_projects_without_opt_in_stay_restricted_and_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TG_BOT_TOKEN": "token", "TG_ALLOWED_USER_IDS": "1",
                   "TG_AGENT_PROJECTS": f"repo={d}"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                loaded = Config.from_env()
        self.assertTrue(loaded.restrict_to_project)
        self.assertEqual(err.getvalue(), "")


    def test_cursor_default_is_where_its_installer_puts_it(self):
        from agentbot import config
        with mock.patch.object(config.os, "name", "nt"):
            self.assertEqual(config.default_cursor_bin({"LOCALAPPDATA": "/L"}),
                             os.path.join("/L", "cursor-agent", "cursor-agent.cmd"))
        with mock.patch.object(config.os, "name", "posix"):
            self.assertEqual(config.default_cursor_bin({}),
                             os.path.expanduser("~/.local/bin/cursor-agent"))

if __name__ == "__main__":
    unittest.main()
