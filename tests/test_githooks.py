"""The pre-push hook keeps main behind pull requests (see .githooks/pre-push)."""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, ".githooks", "pre-push")


# on Windows "bash" is often the WSL launcher with no Linux installed; the hook is for
# maintainers on macOS/Linux
@unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("git")
                     and os.path.isdir(os.path.join(ROOT, ".git")),
                     "needs bash and a git checkout on macOS/Linux")
class PrePushTests(unittest.TestCase):
    def run_hook(self, stdin, **env):
        return subprocess.run(["bash", HOOK, "origin", "url"], input=stdin, cwd=ROOT,
                              capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, **env))

    def test_a_push_to_main_is_refused_before_any_test_runs(self):
        r = self.run_hook("refs/heads/fix abc refs/heads/main def\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("pull request", r.stderr)
        self.assertNotIn("running tests", r.stdout)
