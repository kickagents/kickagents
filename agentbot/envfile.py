"""Read and update `secrets.env` (lines like `export NAME="value"`).

Used by the installer and the Telegram setup wizard to save settings. Writes are atomic
(temp file + rename), keep every other line and comment as is, and leave the file
readable by the owner only (0600).
"""

from __future__ import annotations

import os
import re
import tempfile

from . import oscompat

_LINE = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$')


def quote(value):
    """Double-quote a value for a shell `source`: escape \\ " $ and backquote."""
    value = str(value)
    for ch in ("\\", '"', "$", "`"):
        value = value.replace(ch, "\\" + ch)
    return f'"{value}"'


def _unquote(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return re.sub(r'\\(["\\$`])', r"\1", raw[1:-1])
    return raw.split(" #", 1)[0].strip()


def read(path):
    """NAME -> value for every assignment in the file (later lines win)."""
    values = {}
    try:
        # utf-8-sig: PowerShell 5.1 and older Notepad save UTF-8 with a BOM, which would
        # hide the first line (often TG_BOT_TOKEN)
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                m = _LINE.match(line)
                if m:
                    values[m.group(1)] = _unquote(m.group(2))
    except OSError:
        pass
    return values


def set_vars(path, values):
    """Set (or, with value None, remove) variables in the file, creating it if needed."""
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
