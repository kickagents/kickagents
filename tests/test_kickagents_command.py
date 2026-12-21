"""bin/kickagents, the command Homebrew installs: copies the package into the user's folder,
keeps their settings, refuses foreign folders. install.sh is replaced by a stub."""

import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipIf(os.name == "nt", "bin/kickagents is a bash script")
class KickagentsCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pkg = os.path.join(self.tmp, "pkg")
        os.makedirs(os.path.join(self.pkg, "bin"))
        os.makedirs(os.path.join(self.pkg, "agentbot"))
        shutil.copy(os.path.join(ROOT, "bin", "kickagents"), os.path.join(self.pkg, "bin"))
        shutil.copy(os.path.join(ROOT, "agentbot", "__init__.py"), os.path.join(self.pkg, "agentbot"))
        with open(os.path.join(self.pkg, "install.sh"), "w") as f:
            f.write('#!/usr/bin/env bash\necho "installer ran in $(pwd) with $*"\n')
        open(os.path.join(self.pkg, "start.sh"), "w").close()
        os.chmod(os.path.join(self.pkg, "install.sh"), 0o755)
        self.home = os.path.join(self.tmp, "home")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cmd(self, *args, home=None):
        env = dict(os.environ, KICKAGENTS_DIR=home or self.home)
        return subprocess.run([os.path.join(self.pkg, "bin", "kickagents"), *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def test_setup_copies_package_and_runs_installer_with_options(self):
        r = self.run_cmd("setup", "--no-start")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("installer ran in ", r.stdout)
        self.assertIn("/home with --no-start", r.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.home, "agentbot", "__init__.py")))

    def test_setup_again_keeps_settings(self):
        self.run_cmd("setup")
        with open(os.path.join(self.home, "secrets.env"), "w") as f:
            f.write("export TG_BOT_TOKEN=keep\n")
        r = self.run_cmd("setup")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("your settings stay", r.stdout)
        with open(os.path.join(self.home, "secrets.env")) as f:
            self.assertEqual(f.read(), "export TG_BOT_TOKEN=keep\n")

    def test_setup_removes_the_helpers_that_moved_into_the_package(self):
        os.makedirs(os.path.join(self.home, "bin"))
        stale = ("acp_bridge.py", "approval_mcp.py", "codex_bridge.py")
        for name in stale + ("supervise.py",):
            open(os.path.join(self.home, "bin", name), "w").close()
        open(os.path.join(self.home, "install.sh"), "w").close()     # an older install
        r = self.run_cmd("setup")
        self.assertEqual(r.returncode, 0, r.stderr)
        left = os.listdir(os.path.join(self.home, "bin"))
        self.assertFalse(set(stale) & set(left))
        self.assertIn("supervise.py", left)                           # the rest is kept

    def test_setup_refuses_a_foreign_folder(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        open(os.path.join(other, "notes.txt"), "w").close()
        r = self.run_cmd("setup", home=other)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a kickagents folder", r.stderr)
        self.assertEqual(os.listdir(other), ["notes.txt"])

    def test_service_commands_need_setup_first(self):
        r = self.run_cmd("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("kickagents setup", r.stderr)

    def test_version_and_help(self):
        r = self.run_cmd("version")
        self.assertEqual(r.returncode, 0)
        self.assertIn("installed: not set up", r.stdout)
        self.assertRegex(r.stdout, r"package:\s+\d+\.\d+")
        self.assertIn("kickagents setup", self.run_cmd("--help").stdout)
        self.assertEqual(self.run_cmd("bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
