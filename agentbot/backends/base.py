"""Shared parts of the agent adapters: the streaming Sink, tool/usage helpers and the
Backend interface with the free-edition defaults."""

import os
import re

from .. import render
from ..outputs import touched_path as outputs_touched_path


# --------------------------------------------------------------------------- #
# Streaming sink - the mutable accumulator a backend fills while parsing events
# --------------------------------------------------------------------------- #

class Sink:
    def __init__(self, emit):
        self.emit = emit                 # callback(str) -> queue a live-progress line
        self.answer = ""                 # final assistant text
        self.partial = ""                # assistant text already streamed live (in place)
        self.retried = False             # API-retry notice shown once (avoid spam)
        self.bg_seen = False             # backend emitted native background-task events
        self.bg_active = {}              # task_id -> description of running background tasks
        self.fg_tasks = set()            # Claude: task ids of foreground commands (not background)
        self.touched = set()             # file paths named by the agent's tools
        self.existed = set()             # ...of those, already there when first named
        self.cwd = ""                    # the run's folder (relative tool paths)
        self.session = None              # session/thread id (kept even if interrupted)
        self.result = None               # raw result dict (claude/cursor) or truthy marker
        self.usage = {}
        self.last_usage = {}
        self.model = ""
        self.init_model = ""             # the model the agent said it runs this turn on
        self.effort = ""
        self.fast = None                 # Cursor: fast mode on/off when the agent says
        self.context_window = None
        self.rate_limits = {}
        self.err = None
        self.wrote_hint = False
        self.blocked = []                # actions the agent was not allowed to take (Cursor/Codex)
        self.inits = 0                   # Claude: turns started in this stream (system init)
        self.stale_turns = 0             # Claude: turns for notices left from an earlier run
        self.call_usage = False          # last_usage came from one API call, not a sum

    def hint(self, text):
        if not self.wrote_hint:
            self.wrote_hint = True
            self.emit(text)


def _cmd_block(label, cmd):
    """Render a shell command as a highlighted code block so it stands out."""
    return f"🔧 {label}\n```sh\n{str(cmd).strip()}\n```"


_PATH_KEYS = ("file_path", "path", "filePath", "target_file", "notebook_path")


_CHECK = object()


def _note_paths(sink, args, existed=_CHECK):
    """Remember file paths a tool call names (used to send files it created), and whether
    each was already there the first time it was named. Claude's tool_use and Cursor's
    "started" come before the tool runs, so a check then tells a new file from an edit
    without a birth time (Linux). `existed`: what the agent itself said (Codex reports a
    change after the fact, with its kind), or None when unknown."""
    if not isinstance(args, dict):
        return
    for k in _PATH_KEYS:
        v = args.get(k)
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip()
        if v in sink.touched:
            continue                     # the first sighting decides
        sink.touched.add(v)
        full = outputs_touched_path(v, getattr(sink, "cwd", ""))
        if existed is _CHECK:
            try:
                there = os.path.lexists(os.path.expanduser(full))
            except (OSError, ValueError):
                there = False
        else:
            there = existed
        if there:
            sink.existed.add(full)


def _emit_tool(sink, name, inp):
    """Emit a tool call - shell commands as a code block, everything else compact."""
    inp = inp or {}
    _note_paths(sink, inp)
    cmd = inp.get("command")
    if isinstance(cmd, str) and cmd.strip():
        sink.emit(_cmd_block(name or "cmd", cmd))
    else:
        sink.emit(f"🔧 {name} {_short_input(inp)}".rstrip())


def _short_input(inp):
    if not isinstance(inp, dict) or not inp:
        return ""
    for k in ("command", "file_path", "path", "query", "pattern", "url",
              "description", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            if k in ("file_path", "path"):
                v = os.path.basename(v) or v
            return "· " + v.replace("\n", " ")[:100]
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return "· " + v.replace("\n", " ")[:100]
    return ""


_LIMIT_MARKERS = (
    "usage limit", "hit your usage limit", "limit reached", "rate limit",
    "actionrequirederror", "resets at", "reset at", "quota", "too many requests",
)


# Claude prints the block as the whole answer of a successful-looking turn:
# "Claude AI usage limit reached|1765300000", "5-hour limit reached ∙ resets 7pm"
_LIMIT_ANSWER = re.compile(
    r"\s*(claude( ai)? )?(usage )?limit reached|\s*you('ve| have) hit your (usage )?limit"
    r"|\s*(5-hour|weekly|session|opus) limit reached", re.I)


def is_limit_answer(answer):
    """True if an agent's whole (short) answer is the usage-limit notice itself. An answer
    that merely talks about limits, quotas or HTTP 401 is not a block."""
    answer = (answer or "").strip()
    return 0 < len(answer) <= 200 and bool(_LIMIT_ANSWER.match(answer))


def is_limit_text(*parts):
    """True if any text fragment looks like a usage/rate-limit block message."""
    text = " ".join(p for p in parts if p).lower()
    return any(m in text for m in _LIMIT_MARKERS)


_AUTH_MARKERS = (
    "authentication required", "not logged in", "not authenticated",
    "agent login", "cursor_api_key", "unauthorized", "invalid api key",
    "please log in", "please login", "401 unauthorized", "status 401",
)


def is_auth_error(*parts):
    """True if a fragment looks like the agent CLI refusing for lack of auth."""
    text = " ".join(p for p in parts if p).lower()
    return any(m in text for m in _AUTH_MARKERS)


def _usage_input_tokens(usage):
    """Best available prompt/context token count across agent event schemas."""
    if not isinstance(usage, dict):
        return None
    values = []
    for keys in (("input_tokens", "inputTokens"),
                 ("cache_read_input_tokens", "cacheReadInputTokens", "cacheReadTokens"),
                 ("cache_creation_input_tokens", "cacheCreationInputTokens",
                  "cacheWriteTokens")):
        value = next((usage.get(key) for key in keys if usage.get(key) is not None), None)
        if isinstance(value, (int, float)):
            values.append(value)
    return sum(values) if values else None


def _context_line(used, window):
    if used is None or not window:
        return "📚 context: unavailable"
    try:
        pct = min(999, (float(used) / float(window)) * 100)
    except (TypeError, ValueError, ZeroDivisionError):
        return "📚 context: unavailable"
    return f"📚 context: {render.ktok(used)} / {render.ktok(window)} ({pct:.0f}%)"


def _window_from_name(model):
    """Context window from a model label such as "Grok 4.7 256K Extra High"."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KM])\b", str(model or ""), re.I)
    if not m:
        return None
    return int(float(m.group(1)) * (1000 if m.group(2).upper() == "K" else 1000000))


def _split_model_effort(model):
    text = str(model or "")
    match = re.search(r"(?:[-_/ ]|^)(low|medium|high|xhigh|max)$", text, re.I)
    if not match:
        return text, ""
    base = text[:match.start()].rstrip("-_/ ")
    return (base, match.group(1).lower()) if base else (text, "")


def bridge_stdin_argv(argv, prompt):
    """helpers/acp_bridge.py and helpers/codex_bridge.py: `--prompt TEXT` -> `--prompt-stdin`."""
    end = argv.index("--") if "--" in argv else len(argv)
    for i in range(end - 1):
        if argv[i] == "--prompt" and argv[i + 1] == prompt:
            return argv[:i] + ["--prompt-stdin"] + argv[i + 2:]
    return None


# --------------------------------------------------------------------------- #
# Base interface
# --------------------------------------------------------------------------- #

class Backend:
    name = "?"
    color = "🟢"

    def build_argv(self, cfg, prompt, cwd, session, st):
        raise NotImplementedError

    def stdin_argv(self, argv, prompt):
        """The same run with `prompt` read from stdin instead of argv, or None when this
        CLI cannot take it there. Only used on Windows when the command line would be
        longer than CreateProcess allows (oscompat.CMDLINE_LIMIT)."""
        return None

    def bin(self, cfg):
        raise NotImplementedError

    def handle_event(self, o, sink):
        """Consume one parsed JSON event, updating the sink."""

    def footer(self, sink, st, cfg):
        return []

    def footer_basic(self, sink, st, cfg):
        """Short footer for the free edition: just the model line, no usage fetch."""
        return self.footer(sink, st, cfg)[:1]

    def usage_report(self):
        """Plan-limits block for the full footer. Implemented by Pro."""
        return ""

    def usage_line(self):
        """Compact plan-limits line. Implemented by Pro."""
        return ""

    def translate(self, text, st):
        """Optionally rewrite the user's text before sending (claude skills)."""
        return text

    def list_models(self, cfg):
        return []

    def list_efforts(self, cfg, model):
        """[(id, label)] supported by model; empty when the CLI has no effort control."""
        return []

    def effort_label(self, cfg, st, model):
        return st.effort_for(self.name) or "default"

    def effort_note(self, model):
        return "Effort uses this agent's model default."

    def list_sessions(self, cwd, limit=10):
        """[(id, epoch_seconds, preview)] newest-first."""
        return []

    def menu_extras(self, cwd, st):
        """Extra '/' menu commands when this backend is active (e.g. claude skills)."""
        return []

    def limits_message(self, cfg, st):
        """Text for /limits."""
        return f"{self.color} {self.name} - no usage endpoint available."

    def limit_reset_epoch(self, cfg):
        """Best-effort epoch (secs) when a hit usage limit resets, else 0.0.
        Used to schedule auto-continue; 0.0 means 'unknown - offer manual only'."""
        return 0.0

    def login_argv(self, cfg):
        """Command that starts a headless login printing a URL, or None when the
        CLI has no such flow (then we can only tell the user to log in on the box)."""
        return None

    def auth_status(self, cfg):
        """(ok, human_text) for the CLI's current authentication."""
        return True, ""

    def last_output(self, cwd, session_id):
        """Last assistant message of a session (shown on /resume). '' if unavailable."""
        return ""


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
