"""Read and update `secrets.env` (lines like `export NAME="value"`).

Used by the installer and the Telegram setup wizard to save settings. Writes are atomic
(temp file + rename), keep every other line and comment as is, and leave the file
readable by the owner only (0600).
"""

from __future__ import annotations

import os
import re
import tempfile
import threading

from . import oscompat

# One writer at a time in this process: the setup wizard, Settings and add-ons (say the Pro
# Mini App saving its address) may save at the same moment, and each write reads the file
# first, so without it the later write would drop the earlier one's change.
_WRITE_LOCK = threading.RLock()

_LINE = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$')


def quote(value):
    """Double-quote a value for a shell `source`: escape \\ " $ and backquote."""
    value = str(value)
    for ch in ("\\", '"', "$", "`"):
        value = value.replace(ch, "\\" + ch)
    return f'"{value}"'


def _closing_quote(raw):
    """Index of the quote that closes raw[0] (a ' or "), or -1. Inside "..." a backslash
    escapes the next character, as in bash."""
    i = 1
    while i < len(raw):
        if raw[0] == '"' and raw[i] == "\\":
            i += 2
            continue
        if raw[i] == raw[0]:
            return i
        i += 1
    return -1


_HOME_VAR = re.compile(r"\$(?:HOME\b|\{HOME\})")


def _double_quoted(inner, home):
    """The text of "...": a backslash before \\, ", $ or ` dropped, an unescaped $HOME
    or ${HOME} expanded (Windows has no HOME variable; bash expands it when it sources
    the file)."""
    out, i = [], 0
    while i < len(inner):
        c = inner[i]
        if c == "\\" and i + 1 < len(inner) and inner[i + 1] in '"\\$`':
            out.append(inner[i + 1])
            i += 2
            continue
        m = _HOME_VAR.match(inner, i) if c == "$" else None
        if m:
            out.append(home)
            i = m.end()
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _unquote(raw, home):
    """The value bash would give: quotes removed, a trailing ` # comment` after the
    closing quote (as in the template's own lines) or after ` #` in a bare value ignored,
    $HOME expanded except inside single quotes or after a backslash."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = _closing_quote(raw)
        rest = raw[end + 1:] if end > 0 else None
        if rest is not None and (not rest.strip() or (rest[0].isspace()
                                                      and rest.strip().startswith("#"))):
            inner = raw[1:end]
            return inner if raw[0] == "'" else _double_quoted(inner, home)
        if len(raw) >= 2 and raw[-1] == raw[0]:
            # no closing quote by bash's rules, e.g. a hand-written "C:\\code\\" whose
            # last backslash looks like an escape: the quotes still go, as before
            inner = raw[1:-1]
            return inner if raw[0] == "'" else _double_quoted(inner, home)
    bare = raw.split(" #", 1)[0].strip()
    return re.sub(r"(?<!\\)" + _HOME_VAR.pattern, lambda _m: home, bare)


def read(path, home=None):
    """NAME -> value for every assignment in the file (later lines win). `home`: what
    $HOME stands for (default: this user's home folder)."""
    home = home or os.path.expanduser("~")
    values = {}
    try:
        # utf-8-sig: PowerShell 5.1 and older Notepad save UTF-8 with a BOM, which would
        # hide the first line (often TG_BOT_TOKEN)
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                m = _LINE.match(line)
                if m:
                    values[m.group(1)] = _unquote(m.group(2), home)
    except OSError:
        pass
    return values


def set_vars(path, values):
    """Set (or, with value None, remove) variables in the file, creating it if needed.
    Writers in this process take turns (read, change, replace as one step)."""
    with _WRITE_LOCK:
        _set_vars(path, values)


def _set_vars(path, values):
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    pending = dict(values)
    out = []
    for line in lines:
        m = _LINE.match(line)
        name = m.group(1) if m else None
        if name in values:
            if name in pending:
                value = pending.pop(name)
                if value is not None:
                    out.append(f"export {name}={quote(value)}")
            continue                                   # drop duplicates / removed vars
        out.append(line)
    for name, value in pending.items():
        if value is not None:
            out.append(f"export {name}={quote(value)}")
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".secrets.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        oscompat.make_private(tmp, 0o600)       # Windows outside the profile: an ACL
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
