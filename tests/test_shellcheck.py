"""ShellCheck over every shell script we ship (skipped where shellcheck is not installed;
the GitHub Ubuntu runners have it)."""

import glob
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = ["install.sh", "start.sh", "bin/kickagents", "tests/run.sh", "tests/e2e/run_all.sh"] + \
    sorted(os.path.relpath(p, ROOT) for p in glob.glob(os.path.join(ROOT, "bin", "*.sh"))) + \
    sorted(os.path.relpath(p, ROOT) for p in glob.glob(os.path.join(ROOT, "tests", "e2e", "*", "*.sh")))


@unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
@unittest.skipIf(os.name == "nt", "shell scripts of macOS/Linux")
class ShellCheckTests(unittest.TestCase):
    def test_scripts_are_clean(self):
        r = subprocess.run(["shellcheck", "-S", "info"] + SCRIPTS, cwd=ROOT,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout[-4000:])


if __name__ == "__main__":
    unittest.main()
