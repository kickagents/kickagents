"""Find files an agent created during a turn, so they can be sent to the chat.

A file counts as *new* when it did not exist in the pre-turn snapshot of the
working directory (robust to editors that rewrite files atomically) or, for paths
the agent's tools reported outside that tree (too deep, in a dot folder, outside
cwd), when it was born after the turn started. Where the system has no birth time
(Linux, Windows before Python 3.12) a modification time says nothing about that:
such a path is new only if it did not exist when the tool call naming it was seen
(`Sink.existed`). Edits to files that already existed are never sent.

Any file - new or old - can also be sent on purpose: the agent puts a
`[[send: <path>]]` line in its reply (see SEND_HINT); the bot hides the line and
attaches the file.
"""

import os
import re

from . import oscompat

MAX_SEND = 10                       # files attached per turn; the rest are listed
MAX_BYTES = 50 * 1024 * 1024        # Telegram bot upload limit
SCAN_DEPTH = 4
SCAN_ENTRIES = 20000                # bound the walk (cwd may be $HOME)
SKIP_DIRS = {"node_modules", "__pycache__", "venv", "target", "build", "dist",
             "Library", "Pictures", "Movies", "Music"}


def _walk(root):
    """Yield file paths under root, bounded by depth and entry count."""
    budget, stack = SCAN_ENTRIES, [(root, 0)]
    while stack and budget > 0:
        d, depth = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                budget -= 1
                if budget <= 0:
                    return
                try:
                    if e.is_dir(follow_symlinks=False):
                        if (depth < SCAN_DEPTH and not e.name.startswith(".")
                                and e.name not in SKIP_DIRS):
                            stack.append((e.path, depth + 1))
                    elif e.is_file(follow_symlinks=False):
                        yield e.path
                except OSError:
                    continue


SEND_HINT = (
    "\n\n[Telegram bot note: you cannot send files to the user yourself. To deliver an "
    "existing file, write a line `[[send: /absolute/path]]` in your reply (one per file, "
    "up to 10); the bot attaches the file and hides that line. Files you newly create "
    "are attached automatically.]")
_RE_SEND = re.compile(r"\[\[send:\s*([^\]\n]+?)\s*\]\]")


def send_requests(text, cwd=""):
    """Paths the agent asked to send via `[[send: path]]`, in order, deduplicated.
    Relative paths resolve against cwd; `~` is expanded."""
    out = []
    for raw in _RE_SEND.findall(text or ""):
        p = os.path.expanduser(raw.strip().strip("`'\""))
        if not os.path.isabs(p):
            p = os.path.join(cwd or "", p)
        try:
            p = os.path.realpath(p)
        except OSError:              # Windows (Python 3.8): an unreachable network share
            continue
        if p not in out:
            out.append(p)
    return out


def strip_send_markers(text):
    """Remove `[[send: ...]]` markers (and lines left empty by them)."""
    if not text or "[[send:" not in text:
        return text
    lines = []
    for line in text.split("\n"):
        cleaned = _RE_SEND.sub("", line)
        if cleaned.strip() or not line.strip():
            lines.append(cleaned.rstrip() if cleaned != line else line)
    return "\n".join(lines)


def snapshot(root):
    """Set of file paths that exist under root before the turn."""
    return set(_walk(root)) if root and os.path.isdir(root) else set()


def _born(path):
    st = os.stat(path)
    born = oscompat.birth_time(st)
    return born if born is not None else float(st.st_mtime)


def touched_path(path, cwd=""):
    """A tool-reported path as new_files compares it: relative paths join cwd."""
    return path if os.path.isabs(path) else os.path.join(cwd or "", path)


def new_files(root, before, touched, since, exclude=(), existed=()):
    """Files created during the turn: present now but not in `before`, plus any
    tool-reported path outside the scanned tree born after `since` (`existed`: such
    paths that were already there when the tool named them; decides where there is no
    birth time). Oldest first."""
    cands = set(_walk(root)) - before if root and os.path.isdir(root) else set()
    reported = set()
    for p in touched or ():
        p = touched_path(p, root)
        if p not in before and p not in cands:
            cands.add(p)
            reported.add(p)
    existed = set(existed or ())
    excl = tuple(os.path.realpath(x) for x in exclude if x)
    out = []
    for p in cands:
        try:
            real = os.path.realpath(p)
            if (any(real == x or real.startswith(x + os.sep) for x in excl)
                    or not os.path.isfile(real) or os.path.getsize(real) == 0
                    or _born(real) < since - 1):
                continue
            if p in reported and p in existed and \
                    oscompat.birth_time(os.stat(real)) is None:
                continue          # an edit seen as "recent" only by its modification time
        except OSError:
            continue
        out.append(real)
    out = sorted(set(out), key=_born)
    return out
