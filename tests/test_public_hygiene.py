"""The public repository carries no private traces: no links into the maintainer's private
folders or repositories, no personal paths or names in test data, English only."""

from __future__ import annotations

import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.relpath(os.path.abspath(__file__), ROOT).replace(os.sep, "/")

# spelled in parts so this file does not match itself
PRIVATE = re.compile("|".join((
    "kickagents" + "-pro/",            # the private add-on's source tree
    "bot" + "-sales",                  # the maintainer's business notes
    "kickagents" + "-workspace",       # the maintainer's local folder layout
    r"/Users/(?!me\b|YOU\b)[a-z]",    # a real home folder (/Users/me is the docs' example)
    "private " + "repo",
)))
CYRILLIC = re.compile("[Ѐ-ӿ]")
BINARY = (".jpg", ".png", ".icns", ".ico", ".gif", ".pdf")


def tracked_files():
    """`git ls-files` in a checkout (git-excluded local files do not count), else every file
    (a release tarball has only tracked files)."""
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                             timeout=30, check=True).stdout
        return [p for p in out.decode("utf-8").split("\0") if p]
    except (OSError, subprocess.SubprocessError):
        files = []
        for base, dirs, names in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "pro")]
            files += [os.path.relpath(os.path.join(base, n), ROOT).replace(os.sep, "/")
                      for n in names]
        return files


class PublicHygieneTests(unittest.TestCase):
    def test_no_private_traces_or_non_english_text(self):
        problems = []
        for rel in tracked_files():
            if rel == SELF or rel.lower().endswith(BINARY):
                continue
            path = os.path.join(ROOT, rel)
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                for n, line in enumerate(f, 1):
                    if PRIVATE.search(line) or CYRILLIC.search(line):
                        problems.append(f"{rel}:{n}: {line.strip()[:120]}")
        self.assertEqual(problems, [])

    def test_the_patterns_catch_what_they_should(self):
        for bad in ("see bot" + "-sales/notes.md", "/Users/" + "alice/x", "private " + "repo",
                    "Тест"):
            self.assertTrue(PRIVATE.search(bad) or CYRILLIC.search(bad), bad)
        for fine in ("/Users/me/work/api", "/home/me/work/api", "kickagents_pro", "Pro add-on"):
            self.assertFalse(PRIVATE.search(fine) or CYRILLIC.search(fine), fine)


if __name__ == "__main__":
    unittest.main()
