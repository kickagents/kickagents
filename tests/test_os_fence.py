"""The OS fence: `agentbot/oscompat.py` is the only place for OS-specific calls.

Scans agentbot/ (with its subpackages) and bin/*.py for APIs that differ between
macOS/Linux and Windows. Comments and docstrings are ignored; code and string literals
(subprocess argv like "launchctl") count. Every occurrence outside oscompat.py must be in
ALLOWED with a reason. A new one fails this test: move it into oscompat.py (and test both
branches in tests/test_oscompat.py), or, if it really belongs where it is, add it to ALLOWED
with a reason. Counts are ceilings: removing an occurrence is always fine, and an entry
with no occurrence left fails so the list only ever shrinks.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tokenize
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TOKENS = {
    "os.killpg": r"\bos\.killpg\b",
    "os.getpgid": r"\bos\.getpgid\b",
    "os.setsid": r"\bos\.setsid\b",
    "start_new_session": r"\bstart_new_session\b",
    "signal.SIGKILL": r"\bsignal\.SIGKILL\b",
    "os.name": r"\bos\.name\b",
    "sys.platform": r"\bsys\.platform\b",
    "IS_WINDOWS": r"\bIS_WINDOWS\b",
    "fcntl": r"\bfcntl\b",
    "msvcrt": r"\bmsvcrt\b",
    "pty": r"\bpty\b",
    "termios": r"\btermios\b",
    "creationflags": r"\bcreationflags\b",
    "launchctl": r"\blaunchctl\b",
    "systemctl": r"\bsystemctl\b",
    "taskkill": r"\btaskkill\b",
}

# Files that are OS-specific by design and are not scanned at all.
EXEMPT = {
    "agentbot/oscompat.py": "the OS boundary itself",
}

# (file, token) -> (max occurrences, why it may stay there)
ALLOWED = {
    ("agentbot/config.py", "os.name"):
        (1, ("default_cursor_bin: %LOCALAPPDATA% path on Windows; config.py stays free of "
             "agent imports (it is the env reader every module loads)")),
    ("agentbot/diag.py", "IS_WINDOWS"):
        (1, "/diag file modes: reads oscompat.IS_WINDOWS, Windows has no Unix modes to show"),
    ("agentbot/wizard.py", "IS_WINDOWS"):
        (3, ("setup text and input only (example path, full-path agent binary, C:\\ paths "
             "typed in the folders step); reads oscompat.IS_WINDOWS")),
    ("agentbot/wizard.py", "sys.platform"):
        (1, "example_path: macOS vs Linux sample folder in the setup text"),
}


def source_files():
    out = []
    for base, _dirs, files in os.walk(os.path.join(ROOT, "agentbot")):
        out += [os.path.join(base, f) for f in files if f.endswith(".py")]
    bin_dir = os.path.join(ROOT, "bin")
    out += [os.path.join(bin_dir, f) for f in os.listdir(bin_dir) if f.endswith(".py")]
    return sorted(os.path.relpath(p, ROOT).replace(os.sep, "/") for p in out)


def code_only(text):
    """The source with comments and docstrings blanked out (line numbers kept)."""
    lines = text.splitlines(True)
    docstrings = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    getattr(body[0], "value", None), ast.Constant) and \
                    isinstance(body[0].value.value, str):
                docstrings.add(body[0].lineno)
    blank = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT or (tok.type == tokenize.STRING
                                            and tok.start[0] in docstrings):
            blank.append((tok.start, tok.end))
    for (sr, sc), (er, ec) in reversed(blank):
        for row in range(sr, er + 1):
            line = lines[row - 1]
            a = sc if row == sr else 0
            b = ec if row == er else len(line.rstrip("\r\n"))
            lines[row - 1] = line[:a] + " " * (b - a) + line[b:]
    return "".join(lines)


def scan(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        code = code_only(f.read())
    found = {}
    for name, pattern in TOKENS.items():
        hits = [code.count("\n", 0, m.start()) + 1 for m in re.finditer(pattern, code)]
        if hits:
            found[name] = hits
    return found


class OsFenceTests(unittest.TestCase):
    def test_os_specific_calls_stay_in_oscompat(self):
        problems = []
        for rel in source_files():
            if rel in EXEMPT:
                continue
            for name, lines in scan(rel).items():
                allowed = ALLOWED.get((rel, name), (0, ""))[0]
                if len(lines) > allowed:
                    problems.append(f"{rel}:{','.join(map(str, lines))}: {name} "
                                    f"({len(lines)} found, {allowed} allowed)")
        self.assertEqual(problems, [], "OS-specific code outside agentbot/oscompat.py: move it "
                         "there or add it to ALLOWED in tests/test_os_fence.py with a reason")

    def test_allow_list_has_no_stale_entries(self):
        files = set(source_files())
        stale = [k for k in ALLOWED if k[0] not in files or k[1] not in scan(k[0])]
        self.assertEqual(stale, [], "nothing left there: remove these ALLOWED entries")
        self.assertTrue(all(reason for _n, reason in ALLOWED.values()))
        self.assertTrue(set(EXEMPT) <= files)

    def test_scanner_sees_code_and_strings_but_not_comments_or_docstrings(self):
        src = ('"""os.killpg in a docstring"""\n'
               'import os  # sys.platform in a comment\n'
               'def f():\n'
               '    """IS_WINDOWS here is prose."""\n'
               '    return os.name == "nt", ["launchctl", "list"]\n')
        code = code_only(src)
        self.assertNotIn("killpg", code)
        self.assertNotIn("sys.platform", code)
        self.assertNotIn("IS_WINDOWS", code)
        self.assertIn('os.name == "nt"', code)
        self.assertIn('"launchctl"', code)
        self.assertEqual(code.count("\n"), src.count("\n"))


if __name__ == "__main__":
    unittest.main()
