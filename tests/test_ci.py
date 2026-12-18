"""CI runs the suite the strict way on every system, and a tag releases only after all of
them passed (.github/workflows/ci.yml, read as text: no YAML parser in the stdlib)."""

from __future__ import annotations

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def strict_flags(line):
    """The interpreter flags before `-m unittest` (`-X dev -W error::ResourceWarning`)."""
    m = re.search(r"python3?\"?\s+((?:-[XW]\s+\S+\s+)+)-m unittest discover -s tests", line)
    return m.group(1).split() if m else None


class CiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.ci = read(".github/workflows/ci.yml")

    def test_ci_uses_the_flags_of_run_sh(self):
        local = strict_flags(read("tests/run.sh"))
        self.assertEqual(local, ["-X", "dev", "-W", "error::ResourceWarning"])
        runs = [line for line in self.ci.splitlines() if "unittest discover" in line]
        self.assertEqual(len(runs), 1, "one test command for every system")
        self.assertEqual(strict_flags(runs[0]), local)

    def test_matrix_covers_every_system_and_release_waits_for_it(self):
        for os_name, python in (("ubuntu-22.04", "3.8"), ("ubuntu-22.04", "3.13"),
                                ("macos-latest", "3.13"), ("macos-15-intel", "3.8"),
                                ("windows-latest", "3.8"), ("windows-latest", "3.13"),
                                ("windows-11-arm", "3.13")):
            self.assertRegex(self.ci, rf"- os: {re.escape(os_name)}\b[^\n]*\n\s+python: \"{python}\"")
        release = self.ci.split("\n  release:", 1)[1]
        self.assertIn("needs: test", release)
        self.assertIn("startsWith(github.ref, 'refs/tags/v')", release)

    def test_no_second_test_workflow(self):
        workflows = sorted(os.listdir(os.path.join(ROOT, ".github", "workflows")))
        self.assertEqual(workflows, ["ci.yml"])


if __name__ == "__main__":
    unittest.main()
