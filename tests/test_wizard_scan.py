"""The setup wizard's folder scan never holds the wizard (BUG-QA-03).

On macOS a background process's first look into Downloads, Documents or Desktop blocks
until somebody answers the privacy dialog on the Mac's screen (seen on the release QA Mac:
os.scandir of ~/Downloads never returned), so "2/4 · Which folders" never reached the owner
on the phone. A fake os.scandir that blocks the way macOS does proves: the guarded folders
are skipped on macOS only, the scan has a time budget, and the wizard answers within it.
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_setup import cbq, msg, setup_app

from agentbot import oscompat, wizard

PRIVACY_FOLDERS = ("Desktop", "Documents", "Downloads")
CLAUDE = [("claude", "Claude Code", "/bin/claude")]


class Case(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="kickagents-qa-home-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        for name in ("code/app", "code/Documents/nested") + \
                tuple(f"{f}/tool" for f in PRIVACY_FOLDERS):
            os.makedirs(os.path.join(self.home, name, ".git"), exist_ok=True)
        self.release = threading.Event()
        self.addCleanup(self.release.set)          # unblock the daemon threads at the end
        self.looked = []

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def blocking_scandir(self, real=os.scandir, block=PRIVACY_FOLDERS):
        """os.scandir as macOS behaves before the privacy dialog is answered."""
        def scandir(path):
            self.looked.append(str(path))
            if os.path.dirname(str(path)) == self.home and os.path.basename(str(path)) in block:
                self.release.wait(30)              # the dialog waits for a click on the Mac
            return real(path)
        return scandir


class FolderScanNeverHangs(Case):
    def test_a_folder_that_blocks_does_not_stop_the_scan(self):
        # the QA repro (tests/test_qa_known_bugs.py on the QA branch), now a regression test
        result = {}
        with mock.patch.object(wizard.os, "scandir", self.blocking_scandir()):
            t = threading.Thread(target=lambda: result.setdefault(
                "repos", wizard.find_repos(self.home)), daemon=True)
            started = time.monotonic()
            t.start()
            t.join(5)
        self.assertFalse(t.is_alive(), "find_repos still scanning after 5 s: the wizard hangs")
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn(self.path("code", "app"), result["repos"])

    def test_the_scan_returns_within_its_budget_with_what_it_found(self):
        # every guarded folder blocks and so does the home folder of a dead network mount:
        # the platform does not matter, the time limit does
        with mock.patch.object(oscompat.sys, "platform", "linux"), \
                mock.patch.object(wizard.os, "scandir", self.blocking_scandir()):
            started = time.monotonic()
            repos = wizard.find_repos(self.home, timeout=0.5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertIn(self.path("code", "app"), repos)

    def test_a_root_that_never_answers_gives_an_empty_list_in_time(self):
        def frozen(path):
            self.release.wait(30)
            return os.scandir(path)
        with mock.patch.object(wizard.os, "scandir", frozen):
            started = time.monotonic()
            self.assertEqual(wizard.find_repos(self.home, timeout=0.3), [])
        self.assertLess(time.monotonic() - started, 2)


class PrivacyFoldersOnMacOnly(Case):
    def test_macos_never_looks_into_the_guarded_folders(self):
        with mock.patch.object(oscompat.sys, "platform", "darwin"), \
                mock.patch.object(wizard.os, "scandir", self.blocking_scandir()):
            started = time.monotonic()
            repos = wizard.find_repos(self.home, timeout=10)
        self.assertLess(time.monotonic() - started, 2, "the scan waited for a guarded folder")
        guarded = {self.path(f) for f in oscompat.MACOS_PRIVACY_DIRS}
        self.assertEqual([p for p in self.looked if p in guarded], [])
        self.assertEqual(sorted(repos), sorted([self.path("code", "app"),
                                                self.path("code", "Documents", "nested")]))

    def test_other_systems_still_scan_those_folders(self):
        with mock.patch.object(oscompat.sys, "platform", "linux"):
            repos = wizard.find_repos(self.home)
            self.assertEqual(wizard.privacy_dirs(), frozenset())
        for f in PRIVACY_FOLDERS:
            self.assertIn(self.path(f, "tool"), repos)

    def test_windows_scans_them_too(self):
        with mock.patch.object(oscompat.sys, "platform", "win32"):
            self.assertEqual(wizard.privacy_dirs(), frozenset())
            self.assertIn(self.path("Downloads", "tool"), wizard.find_repos(self.home))


def buttons(markup):
    return [b["text"] for row in (markup or {}).get("inline_keyboard", []) for b in row]


class WizardAnswersInTime(Case):
    def projects_text(self, bot):
        texts = [t for _, t, _ in bot.tg.markup if "Which folders" in t]
        return texts[-1] if texts else ""

    def test_the_projects_step_reaches_the_phone_while_a_folder_blocks(self):
        bot = setup_app(self.home, code="", allowed={7})
        with mock.patch.object(wizard, "SCAN_SECONDS", 0.5), \
                mock.patch.object(oscompat.sys, "platform", "linux"), \
                mock.patch.object(wizard.os, "scandir", self.blocking_scandir()), \
                mock.patch.object(wizard, "find_agents", return_value=CLAUDE):
            started = time.monotonic()
            bot.wiz().start(7)                         # the scan starts here, off this thread
            self.assertLess(time.monotonic() - started, 0.5, "start waited for the scan")
            bot.handle_callback(cbq("wz:agent:claude"))
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3, "the projects step waited for a blocked folder")
        self.assertIn("2/4 · Which folders", self.projects_text(bot))
        self.assertIn("⬜ app · " + os.path.join("~", "code"), buttons(bot.tg.markup[-1][2]))

    def test_macos_tells_the_owner_how_to_add_a_guarded_folder(self):
        bot = setup_app(self.home, code="", allowed={7})
        with mock.patch.object(oscompat.sys, "platform", "darwin"), \
                mock.patch.object(wizard, "find_agents", return_value=CLAUDE):
            bot.wiz().start(7)
            bot.handle_callback(cbq("wz:agent:claude"))
            text = self.projects_text(bot)
            self.assertIn("Desktop, Documents and Downloads are not searched", text)
            self.assertFalse([b for b in buttons(bot.tg.markup[-1][2]) if "Downloads" in b])
            bot.handle_message(msg(self.path("Downloads", "tool")))     # added by its path
        self.assertIn("☑️ tool · " + os.path.join("~", "Downloads"), buttons(bot.tg.edits[-1][3]))   # the list, updated
        self.assertIn(self.path("Downloads", "tool"), bot.wiz().chats[7]["cands"])

    def test_other_systems_do_not_mention_it(self):
        bot = setup_app(self.home, code="", allowed={7})
        with mock.patch.object(oscompat.sys, "platform", "linux"), \
                mock.patch.object(wizard, "find_agents", return_value=CLAUDE):
            bot.wiz().start(7)
            bot.handle_callback(cbq("wz:agent:claude"))
        self.assertNotIn("not searched", self.projects_text(bot))

    def typed(self, path, stat_fn, platform):
        """Open the projects step, then send `path` while os.stat behaves like stat_fn."""
        bot = setup_app(self.home, code="", allowed={7})
        with mock.patch.object(wizard, "find_agents", return_value=CLAUDE), \
                mock.patch.object(oscompat.sys, "platform", platform):
            bot.wiz().start(7)
            bot.handle_callback(cbq("wz:agent:claude"))
            with mock.patch.object(wizard, "PATH_CHECK_SECONDS", 0.3), \
                    mock.patch.object(wizard.os, "stat", stat_fn):
                started = time.monotonic()
                self.assertTrue(bot.wiz().on_text(7, path))
                self.assertLess(time.monotonic() - started, 2)
        w = bot.wiz().chats[7]                     # not ticked (other systems list it)
        self.assertFalse([i for i in w["sel"] if w["cands"][i] == path])
        return bot.tg.sent[-1][1]

    def blocking_stat(self, path_to_block):
        real_stat = os.stat

        def stat_fn(path, *a, **kw):
            if str(path) == path_to_block:
                self.release.wait(30)              # the privacy dialog, or a NAS spinning up
            return real_stat(path, *a, **kw)
        return stat_fn

    def denying_stat(self, path_to_deny):
        real_stat = os.stat

        def stat_fn(path, *a, **kw):
            if str(path) == path_to_deny:
                raise PermissionError(1, "Operation not permitted", str(path))
            return real_stat(path, *a, **kw)
        return stat_fn

    def test_a_typed_path_that_blocks_on_macos_mentions_the_dialog_and_a_slow_drive(self):
        guarded = self.path("Documents", "tool")
        text = self.typed(guarded, self.blocking_stat(guarded), "darwin")
        self.assertIn("did not answer in time", text)
        self.assertIn("Privacy & Security", text)
        self.assertIn("network drive", text)
        self.assertIn("send the path again", text)

    def test_a_typed_path_that_blocks_elsewhere_mentions_only_a_slow_drive(self):
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform):
                nas = self.path("Downloads", "tool")
                text = self.typed(nas, self.blocking_stat(nas), platform)
                self.assertIn("did not answer in time", text)
                self.assertIn("network drive", text)
                self.assertIn("send the path again", text)
                self.assertNotIn("Mac", text)
                self.assertNotIn("Privacy & Security", text)

    def test_a_denied_folder_is_not_called_missing(self):
        guarded = self.path("Documents", "tool")
        text = self.typed(guarded, self.denying_stat(guarded), "darwin")
        self.assertIn("macOS denied access to " + guarded, text)
        self.assertIn("Privacy & Security, Files and Folders", text)
        self.assertNotIn("Not a folder", text)
        text = self.typed(guarded, self.denying_stat(guarded), "linux")
        self.assertIn("No permission to open " + guarded, text)
        self.assertNotIn("macOS", text)
        self.assertNotIn("Not a folder", text)

    def test_a_missing_folder_is_still_not_a_folder(self):
        gone = self.path("nope")
        self.assertIn("Not a folder: " + gone, self.typed(gone, os.stat, "darwin"))

    def test_sending_a_slow_path_again_reuses_the_running_check(self):
        nas = self.path("code", "app")
        calls = []
        stat_fn = self.blocking_stat(nas)

        def counting(path, *a, **kw):
            if str(path) == nas:
                calls.append(path)
            return stat_fn(path, *a, **kw)
        with mock.patch.object(wizard.os, "stat", counting):
            self.assertEqual(wizard.check_folder(nas, timeout=0.2), ("", wizard.FOLDER_SLOW))
            self.assertEqual(wizard.check_folder(nas, timeout=0.2), ("", wizard.FOLDER_SLOW))
            self.assertEqual(len(calls), 1)            # one thread, not one per resend
            self.release.set()                         # the drive is up
            self.assertEqual(wizard.check_folder(nas, timeout=2), (nas, wizard.FOLDER_OK))
        self.assertEqual(len(calls), 1)                # the answer came from that check
        self.assertEqual(wizard.check_folder(nas, timeout=2), (nas, wizard.FOLDER_OK))

    def test_the_scan_runs_in_the_background_while_the_agent_is_picked(self):
        # the list is ready when the agent button is tapped: no wait on the polling thread
        bot = setup_app(self.home, code="", allowed={7})
        with mock.patch.object(wizard, "SCAN_SECONDS", 0.5), \
                mock.patch.object(oscompat.sys, "platform", "linux"), \
                mock.patch.object(wizard.os, "scandir", self.blocking_scandir()), \
                mock.patch.object(wizard, "find_agents", return_value=CLAUDE):
            bot.wiz().start(7)
            time.sleep(0.9)                            # the owner reads "1/4" meanwhile
            started = time.monotonic()
            bot.handle_callback(cbq("wz:agent:claude"))
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.3, "the scan started only when the agent was picked")
        self.assertIn("⬜ app · " + os.path.join("~", "code"), buttons(bot.tg.markup[-1][2]))

if __name__ == "__main__":
    unittest.main()
