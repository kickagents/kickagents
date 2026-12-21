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
        for os_name, python in (("ubuntu-22.04", "3.9"), ("ubuntu-22.04", "3.13"),
                                ("macos-latest", "3.13"), ("macos-15-intel", "3.9"),
                                ("windows-latest", "3.9"), ("windows-latest", "3.13"),
                                ("windows-11-arm", "3.13")):
            self.assertRegex(self.ci, rf"- os: {re.escape(os_name)}\b[^\n]*\n\s+python: \"{python}\"")
        release = self.ci.split("\n  release:", 1)[1]
        self.assertIn("needs: [lint, test, package]", release)
        self.assertIn("startsWith(github.ref, 'refs/tags/v')", release)

    def test_lint_job_and_read_only_default_token(self):
        self.assertRegex(self.ci, r"\npermissions:\n  contents: read\n")
        lint = self.ci.split("\n  lint:", 1)[1].split("\n  test:", 1)[0]
        self.assertRegex(lint, r"pip install ruff==[\d.]+ mypy==[\d.]+")   # pinned dev tools
        self.assertIn("ruff check", lint)
        self.assertIn("run: mypy", lint)
        self.assertIn("[tool.ruff]", read("pyproject.toml"))
        self.assertIn("[tool.mypy]", read("pyproject.toml"))

    def test_no_second_test_workflow(self):
        workflows = sorted(os.listdir(os.path.join(ROOT, ".github", "workflows")))
        self.assertEqual(workflows, ["ci.yml"])


class PythonMinimumTests(unittest.TestCase):
    """One promised minimum (3.9: the Pro add-on is built for 3.9+) in every check and doc,
    and CI tests exactly that version."""

    def test_checks_docs_and_ci_agree_on_python_3_9(self):
        for rel, needle in (("install.sh", "sys.version_info >= (3, 9)"),
                            ("install.sh", "Python 3.9+ is required"),
                            ("install.ps1", "sys.version_info >= (3, 9)"),
                            ("install.ps1", "Python 3.9+ not found"),
                            ("agentbot/diag.py", "sys.version_info < (3, 9)"),
                            ("pyproject.toml", 'requires-python = ">=3.9"'),
                            ("README.md", "Python 3.9+"),
                            ("CONTRIBUTING.md", "Python 3.9+"),
                            ("docs/QUICKSTART.md", "Python 3.9 or newer"),
                            (".github/workflows/ci.yml", 'python: "3.9"               # the oldest')):
            self.assertIn(needle, read(rel), rel)
        for rel in ("install.sh", "install.ps1", "agentbot/diag.py", "pyproject.toml", "README.md",
                    "CONTRIBUTING.md", "docs/QUICKSTART.md", "docs/TROUBLESHOOTING.md",
                    ".github/PULL_REQUEST_TEMPLATE.md", ".github/workflows/ci.yml"):
            self.assertNotRegex(read(rel), r"3\.8\b|\(3, 8\)", rel)


if __name__ == "__main__":
    unittest.main()
