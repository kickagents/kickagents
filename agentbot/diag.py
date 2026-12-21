"""`/diag`: one message with everything needed to debug a setup.

Safe to paste into a support chat: no tokens, no e-mail addresses, no file contents
(and the transport masks secrets anyway). Agent checks call each CLI's own version and
login-status commands, with a short timeout.
"""

from __future__ import annotations

import json
import os
import platform
import re
import stat
import subprocess
import sys
import time

from . import __version__, oscompat, wizard

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

STATUS_ARGS = {
    "claude": ["auth", "status"],
    "cursor": ["status"],
    "codex": ["login", "status"],
}


def _run(argv, timeout=8):
    try:
        p = subprocess.run(oscompat.resolve_argv(argv), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL, **oscompat.run_kwargs())
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return -1, str(e)


def _logged_in(name, rc, out):
    """True / False / None (unknown) from a CLI's login-status output."""
    if name == "claude":
        try:
            return bool(json.loads(out).get("loggedIn"))
        except (ValueError, AttributeError):
            return None if rc else True
    low = out.lower()
    if "not logged in" in low or "logged out" in low or "not authenticated" in low:
        return False
    if "logged in" in low:
        return True
    return None


def agent_lines(cfg, run=_run):
    found = {name: path for name, _, path in wizard.find_agents(cfg)}
    lines = []
    for name, label, _ in wizard.AGENTS:
        path = found.get(name)
        if not path:
            lines.append(f"  ⚪ {label}: not installed")
            continue
        rc, out = run([path, "--version"])
        version = (out.splitlines() or ["?"])[0][:40] if rc == 0 else "version unknown"
        rc, out = run([path] + STATUS_ARGS[name])
        login = _logged_in(name, rc, out)
        mark = {True: "logged in", False: "NOT logged in", None: "login unknown"}[login]
        icon = "🟢" if login else ("🔴" if login is False else "🟡")
        default = " (default)" if cfg.default_backend == name else ""
        lines.append(f"  {icon} {label}{default}: {_EMAIL.sub('<email>', version)}, {mark}")
    return lines


def _uptime(started):
    s = int(time.time() - started)
    h, m = s // 3600, (s % 3600) // 60
    return f"{h}h {m}m" if h else f"{m}m"


def _mode(path):
    if oscompat.IS_WINDOWS:          # no Unix modes: the user's profile is private already
        return None if not os.path.exists(path) else "private (Windows profile)"
    try:
        return oct(stat.S_IMODE(os.stat(path).st_mode))[2:]
    except OSError:
        return None


def report(app, run=_run):
    cfg = app.cfg
    lines = [f"🩺 kickagents {__version__} · {app.hooks.edition} edition",
             f"License: {getattr(app, 'pro_status', '') or 'none'}",
             (f"Python {platform.python_version()} · {platform.system()} {platform.release()} "
              f"({platform.machine()})")]
    if getattr(app, "started_at", 0):
        lines.append(f"Uptime: {_uptime(app.started_at)}")
    lines.append(f"Owner: {len(cfg.allowed_ids)} whitelisted user(s) · private chats only")

    lines.append("Agents:")
    lines += agent_lines(cfg, run)

    if not cfg.restrict_to_project:
        lines.append("Folders: ⚠️ FREE NAVIGATION, the whole disk is reachable")
    elif not cfg.projects:
        lines.append("Folders: none yet, setup not finished (/setup)")
    else:
        lines.append(f"Folders: {len(cfg.projects)} project(s); agents start there "
                     "(not a sandbox, see the line below)")
        for p in cfg.projects:
            ok = "✅" if os.path.isdir(p.path) else "❌ missing"
            lines.append(f"  {ok} {p.name}")

    lines.append(f"Agent sandbox (Cursor/Codex): {'on' if getattr(cfg, 'sandbox', False) else 'off'}")
    lines.append(f"Secret masking: {'on' if getattr(cfg, 'redact_secrets', True) else 'OFF'}")
    secrets = getattr(cfg, "secrets_path", "")
    if secrets:
        mode = _mode(secrets)
        private = mode in (None, "600", "400", "private (Windows profile)")
        warn = "" if private else " ⚠️ run: chmod 600 secrets.env"
        lines.append(f"secrets.env: {'mode ' + mode if mode else 'not found'}{warn}")
    log_mode = _mode(cfg.log_path)
    lines.append(f"Audit log: {'mode ' + log_mode if log_mode else 'not created yet'}")
    lines.append(f"Start mode: {os.environ.get('TG_AGENT_START_MODE') or 'not set'}"
                 f" · pid {os.getpid()}")
    if sys.version_info < (3, 9):  # noqa: UP036 - /diag may run under any python3 the owner has
        lines.append("⚠️ Python 3.9+ is required")
    return "\n".join(lines)
