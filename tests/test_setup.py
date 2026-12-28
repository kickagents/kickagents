import dataclasses
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_app import cfg, fake_app

from agentbot import diag, envfile, wizard
from agentbot.config import Project


class EnvFileTests(unittest.TestCase):
    def test_set_update_remove_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "secrets.env")
            with open(path, "w") as f:
                f.write('# comment\nexport TG_BOT_TOKEN="t"\nexport A="1"\nexport A="dup"\n')
            envfile.set_vars(path, {"A": "x y", "B": 'q"$`\\', "TG_BOT_TOKEN": None})
            with open(path) as f:
                text = f.read()
            self.assertIn("# comment", text)
            self.assertNotIn("TG_BOT_TOKEN", text)
            self.assertEqual(text.count("export A="), 1)
            self.assertEqual(envfile.read(path), {"A": "x y", "B": 'q"$`\\'})
            if os.name != "nt":  # Windows: no Unix modes
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_a_file_saved_with_a_bom_keeps_its_first_line(self):
        # PowerShell 5.1 `Set-Content -Encoding utf8` writes a BOM before TG_BOT_TOKEN
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "secrets.env")
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write('TG_BOT_TOKEN="1:abc"\nexport A=x\n')
            self.assertEqual(envfile.read(path), {"TG_BOT_TOKEN": "1:abc", "A": "x"})
            envfile.set_vars(path, {"A": "y"})
            self.assertEqual(envfile.read(path), {"TG_BOT_TOKEN": "1:abc", "A": "y"})

    def test_quoted_value_followed_by_a_comment(self):
        # the template's own lines: bin/supervise.py (Windows) and a pip install read them
        # with this parser, not a shell, so it must give what bash gives
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "secrets.env")
            with open(path, "w") as f:
                f.write('export TG_AGENT_DEFAULT_AGENT=""              # claude | cursor | codex\n'
                        'export TG_AGENT_TIMEOUT_SEC="0"   # shared; 0 = no timeout\n'
                        "export S='a # b'  # single quotes\n"
                        'export E="say \\"hi\\" # not a comment"  # comment\n'
                        'export P=plain  # comment\n'
                        'export H="#start"\n'
                        'export U="unterminated  # left as written\n')
            self.assertEqual(envfile.read(path), {
                "TG_AGENT_DEFAULT_AGENT": "", "TG_AGENT_TIMEOUT_SEC": "0", "S": "a # b",
                "E": 'say "hi" # not a comment', "P": "plain", "H": "#start",
                "U": '"unterminated',
            })

    def test_home_is_expanded_like_bash(self):
        home = "C:\\Users\\Ann Lee"           # Windows: no HOME variable, backslashes
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "secrets.env")
            envfile.set_vars(path, {"SAVED": "ab$HOME!"})     # a literal the bot saved
            with open(path, "a") as f:
                f.write('export LOG="$HOME/.audit.log"   # comment\n'
                        'export BASE="${HOME}"\n'
                        "export SINGLE='$HOME/x'\n"
                        'export BARE=$HOME/y\n'
                        'export KEEP="$HOMEBREW/x $HOME_X"\n'
                        'export WINDIR="C:\\code\\"\n')
            self.assertEqual(envfile.read(path, home), {
                "SAVED": "ab$HOME!", "LOG": home + "/.audit.log", "BASE": home,
                "SINGLE": "$HOME/x", "BARE": home + "/y", "KEEP": "$HOMEBREW/x $HOME_X",
                "WINDIR": "C:\\code\\",
            })

    @unittest.skipIf(os.name == "nt", "secrets.env is sourced by bash only on macOS/Linux")
    def test_home_matches_a_real_bash(self):
        import subprocess
        # only $HOME: other variables stay as text here (bash would expand them too)
        names = ("SAVED", "LOG", "BASE", "SINGLE", "BARE")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "secrets.env")
            envfile.set_vars(path, {"SAVED": "a$HOME`b\\\"c"})
            with open(path, "a") as f:
                f.write('export LOG="$HOME/.audit.log"   # comment\nexport BASE="${HOME}"\n'
                        "export SINGLE='$HOME/x'\nexport BARE=$HOME/y\n")
            script = f'source "{path}"; ' + "; ".join(f'printf "%s\\0" "${n}"' for n in names)
            out = subprocess.run(["bash", "-c", script], env={"HOME": d, "PATH": os.defpath},
                                 capture_output=True, text=True).stdout.split("\0")[:-1]
            got = envfile.read(path, d)
            self.assertEqual([got[n] for n in names], out)

    def test_cursor_bin_left_empty_uses_the_default_for_this_system(self):
        from agentbot import config
        env = {"TG_BOT_TOKEN": "1:abc", "TG_AGENT_CURSOR_BIN": ""}
        if "LOCALAPPDATA" in os.environ:                    # Windows keeps its default path
            env["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = config.Config.from_env()
            self.assertEqual(cfg.cursor_bin, config.default_cursor_bin())

    def test_old_template_cursor_path_means_the_default_when_missing(self):
        from agentbot import config
        missing = os.path.join(tempfile.gettempdir(), "no-such-home", ".local", "bin",
                               "cursor-agent")
        self.assertEqual(config._cursor_bin(missing), config.default_cursor_bin())
        self.assertEqual(config._cursor_bin("C:\\Users\\ann/.local/bin/cursor-agent"),
                         config.default_cursor_bin())
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, ".local", "bin", "cursor-agent")
            os.makedirs(os.path.dirname(real))
            open(real, "w").close()
            self.assertEqual(config._cursor_bin(real), real)
        self.assertEqual(config._cursor_bin("D:\\tools\\cursor.cmd"), "D:\\tools\\cursor.cmd")

    def test_template_reads_like_bash(self):
        template = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "templates", "secrets.env.example")
        values = envfile.read(template)
        self.assertEqual(values["TG_AGENT_DEFAULT_AGENT"], "")
        self.assertEqual(values["TG_AGENT_START_MODE"], "ask")
        for name, value in values.items():
            self.assertFalse(value.startswith(('"', "'")), f"{name} kept its quotes: {value!r}")

    @unittest.skipIf(os.name == "nt", "secrets.env is sourced by bash only on macOS/Linux")
    def test_value_survives_a_real_shell(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.env")
            tricky = 'a b"c$HOME`x`\\z'
            envfile.set_vars(path, {"V": tricky})
            import subprocess
            out = subprocess.run(["bash", "-c", f'source "{path}"; printf %s "$V"'],
                                 capture_output=True, text=True).stdout
            self.assertEqual(out, tricky)


def _wait(pred, timeout=5.0):
    """/license downloads Pro in a background thread: wait for it to answer."""
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end and not pred():
        time.sleep(0.01)
    return pred()


def setup_app(d, code="pair-code-123", allowed=frozenset()):
    c = dataclasses.replace(cfg(), allowed_ids=set(allowed), setup_code=code,
                            secrets_path=os.path.join(d, "secrets.env"), home_dir=d,
                            log_path=os.path.join(d, "audit.log"))
    bot = fake_app(c)
    bot._project_notice = ""
    return bot


def msg(text, user=7):
    return {"chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text}


def cbq(data, user=7):
    return {"id": "q", "from": {"id": user}, "data": data,
            "message": {"chat": {"id": user}, "message_id": 5}}


class PairingTests(unittest.TestCase):
    def test_right_code_makes_sender_the_owner(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d)
            with mock.patch.object(wizard, "find_agents", return_value=[]):
                bot.handle_message(msg("/start pair-code-123"))
            self.assertEqual(bot.cfg.allowed_ids, {7})
            self.assertEqual(bot.cfg.setup_code, "")
            saved = envfile.read(os.path.join(d, "secrets.env"))
            self.assertEqual(saved["TG_ALLOWED_USER_IDS"], "7")
            self.assertNotIn("TG_AGENT_SETUP_CODE", saved)
            self.assertTrue(any("Paired" in t for _, t in bot.tg.sent))

    def test_wrong_code_pairs_nobody_and_locks_after_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d)
            for _ in range(wizard.MAX_PAIR_ATTEMPTS + 3):
                bot.handle_message(msg("/start guess"))
            bot.handle_message(msg("/start pair-code-123"))      # too late for user 7
            self.assertEqual(bot.cfg.allowed_ids, set())
            self.assertEqual(len(bot.tg.sent), wizard.MAX_PAIR_ATTEMPTS)

    def test_pairing_stops_after_too_many_failures_from_many_accounts(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d)
            with mock.patch.object(wizard, "MAX_PAIR_FAILURES_TOTAL", 6):
                for user in range(100, 103):                     # 3 accounts x 2 wrong codes
                    for _ in range(2):
                        bot.handle_message(msg("/start guess", user=user))
                bot.handle_message(msg("/start pair-code-123", user=200))   # right code, too late
            self.assertEqual(bot.cfg.allowed_ids, set())
            self.assertLessEqual(len(bot.wiz().failed), 6)

    def test_without_code_only_shows_user_id(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="")
            bot.handle_message(msg("hi"))
            self.assertEqual(bot.cfg.allowed_ids, set())
            self.assertIn("Your user id: 7", bot.tg.sent[0][1])


class WizardFlowTests(unittest.TestCase):
    def test_full_setup_saves_and_applies_without_restart(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("api", "web"):
                os.makedirs(os.path.join(d, "work", name, ".git"))
            typed = os.path.join(d, "notes")
            os.makedirs(typed)
            bot = setup_app(d, code="", allowed={7})
            agents = [("codex", "Codex", "/bin/codex")]
            with mock.patch.object(wizard, "find_agents", return_value=agents):
                bot.handle_message(msg("hello"))                   # setup mode -> wizard
                self.assertIn("Which agent", bot.tg.markup[-1][1])
                bot.handle_callback(cbq("wz:agent:codex"))
                cands = bot.wiz().chats[7]["cands"]
                self.assertEqual(len(cands), 2)
                bot.handle_callback(cbq("wz:prj:0"))
                bot.handle_message(msg(typed))                     # a typed path
                bot.handle_callback(cbq("wz:done"))
                self.assertIn("3/4", bot.tg.edits[-1][2])
                self.assertFalse(bot.cfg.projects)                 # not saved before the end
                bot.handle_callback(cbq("wz:perm:ask"))
                self.assertIn("4/4", bot.tg.edits[-1][2])
                bot.handle_callback(cbq("wz:nav:on"))              # free edition: locked
                self.assertIn(("q", "Every folder is a Pro feature"), bot.tg.cbq)
                bot.handle_callback(cbq("wz:nav:off"))
            self.assertTrue(bot.cfg.approvals)
            self.assertTrue(bot.cfg.restrict_to_project)
            self.assertEqual(bot.cfg.default_backend, "codex")
            self.assertEqual([p.path for p in bot.cfg.projects],
                             [os.path.realpath(cands[0]), os.path.realpath(typed)])
            saved = envfile.read(os.path.join(d, "secrets.env"))
            self.assertEqual(saved["TG_AGENT_DEFAULT_AGENT"], "codex")
            self.assertIn("notes=", saved["TG_AGENT_PROJECTS"])
            st = bot.store.get(7)
            self.assertEqual(st.cwd, bot.cfg.projects[0].path)
            # the chat is live right away: the next message runs the agent, no extra "new" tap
            self.assertTrue(st.active)
            self.assertEqual(st.backend, "codex")
            done = [e[2] for e in bot.tg.edits if "Setup done" in e[2]]
            self.assertIn("Send your first task now", done[-1])
            self.assertFalse(bot.wiz().setup_pending())
            # free edition: the last step offers Pro through the store bot (URL buttons only)
            text, markup = bot.tg.markup[-1][1], bot.tg.markup[-1][2]
            self.assertIn("/license <key>", text)
            urls = [b["url"] for row in markup["inline_keyboard"] for b in row]
            self.assertEqual(urls, [f"https://t.me/{wizard.STORE_BOT}?start=trial",
                                    f"https://t.me/{wizard.STORE_BOT}"])

    def test_license_downloads_pro_when_missing(self):
        import dataclasses

        from agentbot import pro_download
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            bot.cfg = dataclasses.replace(bot.cfg, license_server="",
                                          license_file=os.path.join(d, "license.key"))
            from agentbot import commands
            done = lambda: not commands._PRO_DOWNLOAD.locked()  # noqa: E731
            with mock.patch.object(pro_download, "installed", return_value=False):
                bot.handle_command(7, bot.store.get(7), "/license KEY")
                self.assertTrue(_wait(lambda: len(bot.tg.sent) >= 2 and done()))
            self.assertIn("Downloading Pro", bot.tg.sent[-2][1])
            self.assertIn("Could not download Pro: Pro download is off", bot.tg.sent[-1][1])
            with mock.patch.object(pro_download, "installed", return_value=False), \
                    mock.patch.object(pro_download, "install", return_value="1.0") as inst, \
                    mock.patch("agentbot.hooks.load_pro", return_value=None):
                bot.handle_command(7, bot.store.get(7), "/license KEY2")
                self.assertTrue(_wait(lambda: inst.called and done()))
            inst.assert_called_once_with("KEY2", "", bot.cfg.pro_dir)

    def test_license_without_key_in_free_edition_offers_the_store(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            bot.handle_command(7, bot.store.get(7), "/license")
            self.assertIn("Free edition", bot.tg.markup[-1][1])
            self.assertIn("start=trial", str(bot.tg.markup[-1][2]))

    def test_setup_mode_never_runs_an_agent(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            st = bot.store.get(7)
            st.active = True
            with mock.patch.object(wizard, "find_agents", return_value=[]), \
                    mock.patch.object(bot, "_deliver") as deliver:
                bot.handle_message(msg("rm -rf everything"))
            deliver.assert_not_called()

    def test_a_typed_path_updates_the_list_instead_of_sending_it_again(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "work", "api", ".git"))
            typed = os.path.join(d, "notes")
            os.makedirs(typed)
            bot = setup_app(d, code="", allowed={7})
            cards = []
            bot.tg.send_card = lambda chat_id, text, markup=None, html=False, silent=True: \
                cards.append(text) or 99
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:agent:claude"))
                self.assertEqual(len(cards), 1)                  # the list, sent once
                edits = len(bot.tg.edits)
                bot.handle_message(msg(typed))
            self.assertEqual(len(cards), 1)                      # not sent again
            self.assertEqual(bot.tg.edits[-1][1], 99)            # the same message, edited
            self.assertGreater(len(bot.tg.edits), edits)
            self.assertIn("notes", str(bot.tg.edits[-1][3]))

    def test_a_windows_path_is_a_typed_folder_there_only(self):
        from agentbot import oscompat
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:agent:claude"))
                with mock.patch.object(oscompat, "IS_WINDOWS", True):
                    self.assertTrue(bot.wiz().on_text(7, "Q:\\no\\such"))
                    self.assertTrue(bot.wiz().on_text(7, "\\\\srv\\none"))
                with mock.patch.object(oscompat, "IS_WINDOWS", False):
                    self.assertFalse(bot.wiz().on_text(7, "Q:\\no\\such"))
            self.assertIn("Not a folder: Q:\\no\\such", bot.tg.sent[-2][1])

    def test_done_needs_a_folder(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:agent:claude"))
                bot.handle_callback(cbq("wz:done"))
            self.assertIn(("q", "Pick at least one folder"), bot.tg.cbq)
            self.assertTrue(bot.wiz().setup_pending())

    def test_unknown_agent_button_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            with mock.patch.object(wizard, "find_agents", return_value=[]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:agent:evil"))
            self.assertEqual(bot.wiz().chats[7]["step"], "agent")


    def finish_setup(self, bot, d, perm, nav, pro=False):
        os.makedirs(os.path.join(d, "work", "api", ".git"), exist_ok=True)
        if pro:
            bot.hooks.allows = lambda feature, n: True
        # a second run starts with the current project ticked: keep it as it is
        pick = () if bot.cfg.projects else ("wz:prj:0",)
        with mock.patch.object(wizard, "find_agents",
                               return_value=[("claude", "Claude Code", "/bin/claude")]):
            bot.wiz().start(7)
            for data in ("wz:agent:claude", *pick, "wz:done", perm, nav):
                bot.handle_callback(cbq(data))
        return envfile.read(os.path.join(d, "secrets.env"))

    def test_allow_everything_and_any_folder_are_saved(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            saved = self.finish_setup(bot, d, "wz:perm:all", "wz:nav:on", pro=True)
            self.assertFalse(bot.cfg.approvals)
            self.assertEqual(bot.cfg.permission_mode, "bypassPermissions")
            self.assertFalse(bot.cfg.restrict_to_project)
            self.assertEqual(saved["TG_AGENT_APPROVALS"], "0")
            self.assertEqual(saved["TG_AGENT_CLAUDE_PERMISSION_MODE"], "bypassPermissions")
            self.assertEqual(saved["TG_AGENT_FREE_NAVIGATION"], "1")
            done = [e[2] for e in bot.tg.edits if "Setup done" in e[2]][-1]
            self.assertIn("Permissions: ⚡ allow everything", done)
            self.assertIn("Folders: 🧭 any folder", done)

    def test_running_setup_again_can_go_back_to_asking(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            self.finish_setup(bot, d, "wz:perm:all", "wz:nav:on", pro=True)
            saved = self.finish_setup(bot, d, "wz:perm:ask", "wz:nav:off", pro=True)
            self.assertTrue(bot.cfg.approvals)
            self.assertEqual(bot.cfg.permission_mode, "acceptEdits")
            self.assertTrue(bot.cfg.restrict_to_project)
            for key in ("TG_AGENT_APPROVALS", "TG_AGENT_CLAUDE_PERMISSION_MODE",
                        "TG_AGENT_FREE_NAVIGATION"):
                self.assertNotIn(key, saved)
            self.assertEqual(bot.store.get(7).cwd, bot.cfg.projects[0].path)

    def test_steps_ignore_buttons_from_another_step(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:perm:all"))          # an old message's button
                bot.handle_callback(cbq("wz:nav:off"))
            self.assertEqual(bot.wiz().chats[7]["step"], "agent")
            self.assertTrue(bot.cfg.approvals)

    def test_setup_again_keeps_the_current_projects_ticked(self):
        # N1: adding a project through setup must not drop the projects already there,
        # including one that is not a git repo (find_repos would never list it)
        with tempfile.TemporaryDirectory() as d:
            notes, api = os.path.join(d, "notes"), os.path.join(d, "work", "api")
            os.makedirs(notes)
            os.makedirs(os.path.join(api, ".git"))
            os.makedirs(os.path.join(d, "work", "web", ".git"))
            bot = setup_app(d, code="", allowed={7})
            bot.hooks.allows = lambda feature, n: True          # Pro: more than 2 projects
            bot.cfg = dataclasses.replace(bot.cfg, projects=(
                Project("notes", os.path.realpath(notes)), Project("api", os.path.realpath(api))))
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                bot.handle_callback(cbq("wz:agent:claude"))
                w = bot.wiz().chats[7]
                self.assertEqual(w["cands"][:2], [os.path.realpath(notes), os.path.realpath(api)])
                self.assertEqual(len(w["cands"]), 3)          # web added once, api not twice
                self.assertEqual(w["sel"], {0, 1})
                listing = str(bot.tg.markup[-1][2]) + str(bot.tg.edits[-1:])
                self.assertIn("☑️ notes", listing)
                web = w["cands"].index(os.path.realpath(os.path.join(d, "work", "web")))
                for data in (f"wz:prj:{web}", "wz:done", "wz:perm:ask", "wz:nav:off"):
                    bot.handle_callback(cbq(data))
            self.assertEqual([p.name for p in bot.cfg.projects], ["notes", "api", "web"])
            saved = envfile.read(os.path.join(d, "secrets.env"))["TG_AGENT_PROJECTS"]
            self.assertEqual(saved.count("="), 3)

    def test_setup_again_can_remove_a_project(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            os.makedirs(a)
            os.makedirs(b)
            bot = setup_app(d, code="", allowed={7})
            bot.cfg = dataclasses.replace(bot.cfg, projects=(
                Project("a", os.path.realpath(a)), Project("b", os.path.realpath(b))))
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.wiz().start(7)
                for data in ("wz:agent:claude", "wz:prj:0", "wz:done", "wz:perm:ask",
                             "wz:nav:off"):
                    bot.handle_callback(cbq(data))
            self.assertEqual([p.name for p in bot.cfg.projects], ["b"])


    def _configured(self, d, **kw):
        a, b = os.path.join(d, "a"), os.path.join(d, "b")
        os.makedirs(a)
        os.makedirs(b)
        os.makedirs(os.path.join(d, "work", "web", ".git"))
        bot = setup_app(d, code="", allowed={7})
        bot.hooks.allows = lambda feature, n: True          # Pro: more than 2 projects
        bot.cfg = dataclasses.replace(bot.cfg, projects=(
            Project("a", os.path.realpath(a)), Project("b", os.path.realpath(b))), **kw)
        return bot

    def test_add_or_remove_projects_opens_the_picker_directly(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._configured(d, default_backend="codex", approvals=False,
                                   permission_mode="bypassPermissions",
                                   restrict_to_project=False)
            envfile.set_vars(os.path.join(d, "secrets.env"), {
                "TG_AGENT_DEFAULT_AGENT": "codex", "TG_AGENT_APPROVALS": "0",
                "TG_AGENT_FREE_NAVIGATION": "1"})
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.handle_callback(cbq("h:setprj"))
                w = bot.wiz().chats[7]
                self.assertEqual(w["step"], "projects")
                self.assertEqual(w["sel"], {0, 1})               # current projects ticked
                listing = str(bot.tg.markup[-1:]) + str(bot.tg.edits[-1:])
                self.assertNotIn("1/4", listing)
                self.assertNotIn("wz:agent:", listing)
                self.assertIn("☑️ a", listing)
                self.assertIn("✅ Save", listing)
                web = w["cands"].index(os.path.realpath(os.path.join(d, "work", "web")))
                bot.handle_callback(cbq("wz:prj:0"))             # remove a
                bot.handle_callback(cbq(f"wz:prj:{web}"))        # add web
                bot.handle_callback(cbq("wz:done"))
            self.assertFalse(bot.wiz().active(7))
            self.assertEqual([p.name for p in bot.cfg.projects], ["b", "web"])
            # agent, permissions and folders are left as they were
            self.assertEqual(bot.cfg.default_backend, "codex")
            self.assertFalse(bot.cfg.approvals)
            self.assertEqual(bot.cfg.permission_mode, "bypassPermissions")
            self.assertFalse(bot.cfg.restrict_to_project)
            saved = envfile.read(os.path.join(d, "secrets.env"))
            self.assertEqual(saved["TG_AGENT_DEFAULT_AGENT"], "codex")
            self.assertEqual(saved["TG_AGENT_APPROVALS"], "0")
            self.assertEqual(saved["TG_AGENT_FREE_NAVIGATION"], "1")
            self.assertEqual(saved["TG_AGENT_PROJECTS"].count("="), 2)
            done = [e[2] for e in bot.tg.edits if "Projects saved" in e[2]][-1]
            self.assertIn("Agent: Codex", done)
            self.assertIn("Projects: b, web", done)
            self.assertIn("Permissions: ⚡ allow everything", done)
            self.assertIn("Folders: 🧭 any folder", done)
            st = bot.store.get(7)
            self.assertEqual(st.backend, "codex")
            self.assertTrue(st.active)
            self.assertEqual(st.cwd, bot.cfg.projects[0].path)

    def test_projects_shortcut_ignores_buttons_of_other_steps(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._configured(d, default_backend="claude")
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.handle_callback(cbq("h:setprj"))
                bot.handle_callback(cbq("wz:perm:all"))          # an old message's button
                bot.handle_callback(cbq("wz:nav:on"))
            self.assertEqual(bot.wiz().chats[7]["step"], "projects")
            self.assertTrue(bot.cfg.approvals)
            self.assertTrue(bot.cfg.restrict_to_project)

    def test_projects_shortcut_without_an_agent_runs_the_full_setup(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._configured(d)                            # no default agent yet
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.handle_callback(cbq("h:setprj"))
            self.assertEqual(bot.wiz().chats[7]["step"], "agent")
            self.assertNotIn("projects_only", bot.wiz().chats[7])
            self.assertIn("1/4", bot.tg.markup[-1][1])

    def test_projects_shortcut_before_any_project_runs_the_full_setup(self):
        with tempfile.TemporaryDirectory() as d:
            bot = setup_app(d, code="", allowed={7})
            bot.cfg = dataclasses.replace(bot.cfg, default_backend="claude")
            self.assertTrue(bot.wiz().setup_pending())
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.handle_callback(cbq("h:setprj"))
            self.assertEqual(bot.wiz().chats[7]["step"], "agent")

    def test_run_setup_again_is_still_the_full_wizard(self):
        with tempfile.TemporaryDirectory() as d:
            bot = self._configured(d, default_backend="claude")
            with mock.patch.object(wizard, "find_agents",
                                   return_value=[("claude", "Claude Code", "/bin/claude")]):
                bot.handle_callback(cbq("h:setup"))
            self.assertEqual(bot.wiz().chats[7]["step"], "agent")


class HelpersTests(unittest.TestCase):
    def test_find_repos_skips_hidden_and_nested(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "a", ".git"))
            os.makedirs(os.path.join(d, "a", "inner", ".git"))      # inside a repo
            os.makedirs(os.path.join(d, ".hidden", "b", ".git"))
            os.makedirs(os.path.join(d, "node_modules", "c", ".git"))
            os.makedirs(os.path.join(d, "x", "y", "z", "deep", ".git"))  # too deep
            self.assertEqual(wizard.find_repos(d), [os.path.realpath(os.path.join(d, "a"))])

    def test_project_names_are_unique(self):
        self.assertEqual(wizard.projects_value(["/a/api", "/b/api"]),
                         [("api", "/a/api"), ("api-2", "/b/api")])


class DiagTests(unittest.TestCase):
    def test_report_is_useful_and_leaks_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            c = dataclasses.replace(cfg((Project("api", d), Project("gone", d + "/x"))),
                                    secrets_path=os.path.join(d, "secrets.env"))
            bot = fake_app(c)
            agents = [("claude", "Claude Code", "/bin/claude"),
                      ("cursor", "Cursor", "/bin/cursor-agent")]

            def run(argv, timeout=8):
                if argv[1:] == ["--version"]:
                    return 0, "2.1.0 (Claude Code)"
                if argv[1:] == ["auth", "status"]:
                    return 0, '{"loggedIn": true, "email": "me@example.com"}'
                return 0, "✓ Logged in as me@example.com"
            with mock.patch.object(wizard, "find_agents", return_value=agents):
                text = diag.report(bot, run=run)
        self.assertIn("free edition", text)
        self.assertIn("Claude Code: 2.1.0 (Claude Code), logged in", text)
        self.assertIn("Codex: not installed", text)
        self.assertIn("✅ api", text)
        self.assertIn("❌ missing gone", text)
        self.assertNotIn("me@example.com", text)

    def test_login_parsing(self):
        self.assertFalse(diag._logged_in("codex", 1, "Not logged in"))
        self.assertTrue(diag._logged_in("codex", 0, "Logged in using ChatGPT"))
        self.assertIsNone(diag._logged_in("cursor", 0, "something else"))
        self.assertFalse(diag._logged_in("claude", 0, '{"loggedIn": false}'))


class InstallerHelperTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "setup_helper", os.path.join(root, "bin", "setup_helper.py"))
        self.h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.h)

    def test_set_get_unset_via_stdin(self):
        import io
        with tempfile.TemporaryDirectory() as d:
            self.h.SECRETS = os.path.join(d, "secrets.env")
            with mock.patch("sys.stdin", io.StringIO("123:AAsecret\n")):
                self.assertEqual(self.h.main(["x", "set", "TG_BOT_TOKEN"]), 0)
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.h.main(["x", "get", "TG_BOT_TOKEN"])
            self.assertEqual(out.getvalue().strip(), "123:AAsecret")
            self.h.main(["x", "unset", "TG_BOT_TOKEN"])
            self.assertEqual(envfile.read(self.h.SECRETS), {})

    def test_pairing_code_is_link_safe_and_random(self):
        import io
        codes = set()
        for _ in range(5):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.h.main(["x", "new-code"])
            code = out.getvalue().strip()
            self.assertRegex(code, r"^[A-Za-z0-9_-]{16,64}$")
            codes.add(code)
        self.assertEqual(len(codes), 5)

    def test_bot_username_checks_token_with_telegram(self):
        import io
        import json as _json

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        body = _json.dumps({"ok": True, "result": {"is_bot": True, "username": "my_bot"}})
        with mock.patch("urllib.request.urlopen", return_value=Resp(body.encode())) as op:
            self.assertEqual(self.h.bot_username("123:AAok\n"), "my_bot")
        self.assertIn("/bot123:AAok/getMe", op.call_args[0][0])
        with mock.patch.dict(os.environ, {"TG_AGENT_API_BASE": "http://127.0.0.1:9"}), \
                mock.patch("urllib.request.urlopen", return_value=Resp(body.encode())) as op:
            self.h.bot_username("123:AAok")
        self.assertEqual(op.call_args[0][0], "http://127.0.0.1:9/bot123:AAok/getMe")
        self.assertIsNone(self.h.bot_username("has space"))
        with mock.patch("urllib.request.urlopen", side_effect=OSError("401")):
            self.assertIsNone(self.h.bot_username("123:AAbad"))

    def _http_error(self, code):
        import urllib.error
        return urllib.error.HTTPError("https://api.telegram.org/bot123:AAsecret/getMe",
                                      code, "x", {}, None)

    def test_check_token_tells_rejected_from_network_problems(self):
        import socket
        import urllib.error
        tok = "123:AAsecret"
        for code in (401, 404):
            with mock.patch("urllib.request.urlopen", side_effect=self._http_error(code)):
                self.assertEqual(self.h.check_token(tok), ("rejected", ""))
        self.assertEqual(self.h.check_token("has space"), ("rejected", ""))
        self.assertEqual(self.h.check_token(""), ("rejected", ""))
        network = [self._http_error(502), self._http_error(429),
                   urllib.error.URLError(socket.gaierror(8, "nodename nor servname")),
                   urllib.error.URLError(ConnectionRefusedError(61, "refused")),
                   socket.timeout("timed out"), ConnectionResetError(54, "reset"),
                   urllib.error.URLError(f"proxy failed for {tok}")]
        for err in network:
            with mock.patch("urllib.request.urlopen", side_effect=err):
                status, reason = self.h.check_token(tok)
            self.assertEqual(status, "network", err)
            self.assertTrue(reason)
            self.assertNotIn(tok, reason)

    def test_check_token_treats_garbled_answer_as_network(self):
        import io

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        with mock.patch("urllib.request.urlopen", return_value=Resp(b"<html>portal</html>")):
            self.assertEqual(self.h.check_token("123:AAx")[0], "network")
        with mock.patch("urllib.request.urlopen", return_value=Resp(b'{"ok": false}')):
            self.assertEqual(self.h.check_token("123:AAx"), ("rejected", ""))

    def test_bot_username_command_exit_codes(self):
        import io
        cases = [(("ok", "my_bot"), 0, "my_bot"), (("rejected", ""), 1, ""),
                 (("network", "timed out"), 3, "timed out")]
        for result, rc, out_text in cases:
            with mock.patch.object(self.h, "check_token", return_value=result), \
                    mock.patch("sys.stdin", io.StringIO("123:AAsecret")), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(self.h.main(["x", "bot-username"]), rc)
            self.assertEqual(out.getvalue().strip(), out_text)
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(self.h.main(["x", "bot-username", "123:AAsecret"]), 2)



class ExamplePathTests(unittest.TestCase):
    def test_the_folder_example_looks_like_a_path_of_this_system(self):
        with mock.patch.object(wizard.oscompat, "IS_WINDOWS", True):
            self.assertEqual(wizard.example_path(), r"C:\Users\me\work\api")
        with mock.patch.object(wizard.oscompat, "IS_WINDOWS", False), \
                mock.patch.object(wizard.sys, "platform", "linux"):
            self.assertEqual(wizard.example_path(), "/home/me/work/api")
        with mock.patch.object(wizard.oscompat, "IS_WINDOWS", False), \
                mock.patch.object(wizard.sys, "platform", "darwin"):
            self.assertEqual(wizard.example_path(), "/Users/me/work/api")

if __name__ == "__main__":
    unittest.main()
