"""Shared parts of the agent adapters: the streaming Sink, tool/usage helpers and the
Backend interface with the free-edition defaults."""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any, Callable

from .. import render
from ..outputs import touched_path as outputs_touched_path

if TYPE_CHECKING:
    from ..config import Config
    from ..state import ChatState

logger = logging.getLogger(__name__)

# What `Sink.event` reports to observers (an add-on such as a phone UI keeps its own log):
#   start        {backend, cwd, prompt}       the run is about to launch the CLI
#   line         {text}                       one live progress line, as handed to `emit` (sent
#                                             before Runner.intercept_emit, so observers also see
#                                             the lines a subclass takes over, say after detaching)
#   tool         {name, input}                the agent calls a tool (input: the raw arguments)
#   tool_result  {ok, text}                   a tool ended with an error or a non-zero exit
#   end          {session, error, answer, cancelled}   the turn is over
EVENT_KINDS = ("start", "line", "tool", "tool_result", "end")

# --------------------------------------------------------------------------- #
# Streaming sink - the mutable accumulator a backend fills while parsing events
# --------------------------------------------------------------------------- #

class Sink:
    """What a backend learns from one run's stream: the answer, the session, usage, and
    the live progress lines it hands to `emit`."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self.emit = emit                 # callback(str) -> queue a live-progress line
        self.answer = ""                 # final assistant text
        self.partial = ""                # assistant text already streamed live (in place)
        self.retried = False             # API-retry notice shown once (avoid spam)
        self.bg_seen = False             # backend emitted native background-task events
        self.bg_active: dict[str, str] = {}   # task_id -> description of running bg tasks
        self.fg_tasks: set[str] = set()  # Claude: task ids of foreground commands
        self.touched: set[str] = set()   # file paths named by the agent's tools
        self.existed: set[str] = set()   # ...of those, already there when first named
        self.cwd = ""                    # the run's folder (relative tool paths)
        self.session: str | None = None  # session/thread id (kept even if interrupted)
        self.result: Any = None          # raw result dict (claude/cursor) or truthy marker
        self.usage: dict[str, Any] = {}
        self.last_usage: dict[str, Any] = {}
        self.model = ""
        self.init_model = ""             # the model the agent said it runs this turn on
        self.effort = ""
        self.fast: bool | None = None    # Cursor: fast mode on/off when the agent says
        self.context_window: int | None = None
        self.rate_limits: dict[str, Any] = {}
        self.err: str | None = None
        self.wrote_hint = False
        self.blocked: list[str] = []     # actions the agent was not allowed to take (Cursor/Codex)
        self.inits = 0                   # Claude: turns started in this stream (system init)
        self.stale_turns = 0             # Claude: turns for notices left from an earlier run
        self.call_usage = False          # last_usage came from one API call, not a sum
        self.cursor_deltas = ""          # Cursor: text of the partial-output deltas so far
        # fn(kind, data) per structured event (see EVENT_KINDS); empty in the free edition
        self.observers: list[Callable[[str, dict[str, Any]], None]] = []

    def observe(self, fn: Callable[[str, dict[str, Any]], None]) -> None:
        """Call `fn(kind, data)` for every structured event of this run."""
        self.observers.append(fn)

    def event(self, kind: str, **data: Any) -> None:
        """Tell the observers about one event. A failing observer is logged and skipped:
        it must never cost the run its answer."""
        for fn in list(self.observers):
            try:
                fn(kind, data)
            except Exception as e:  # an observer bug must not break the run
                logger.warning("sink observer (%s): %s", kind, e, exc_info=True)

    def hint(self, text: str) -> None:
        if not self.wrote_hint:
            self.wrote_hint = True
            self.emit(text)


def _cmd_block(label: str, cmd: object) -> str:
    """Render a shell command as a highlighted code block so it stands out."""
    return f"🔧 {label}\n```sh\n{str(cmd).strip()}\n```"


_PATH_KEYS = ("file_path", "path", "filePath", "target_file", "notebook_path")


_CHECK = object()


def _note_paths(sink: Sink, args: object, existed: object = _CHECK) -> None:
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
            there = bool(existed)
        if there:
            sink.existed.add(full)


def _emit_tool(sink: Sink, name: str, inp: dict | None) -> None:
    """Emit a tool call - shell commands as a code block, everything else compact."""
    inp = inp or {}
    _note_paths(sink, inp)
    sink.event("tool", name=name or "", input=inp)
    cmd = inp.get("command")
    if isinstance(cmd, str) and cmd.strip():
        sink.emit(_cmd_block(name or "cmd", cmd))
    else:
        sink.emit(f"🔧 {name} {_short_input(inp)}".rstrip())


def _short_input(inp: object) -> str:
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


def is_limit_answer(answer: str | None) -> bool:
    """True if an agent's whole (short) answer is the usage-limit notice itself. An answer
    that merely talks about limits, quotas or HTTP 401 is not a block."""
    answer = (answer or "").strip()
    return 0 < len(answer) <= 200 and bool(_LIMIT_ANSWER.match(answer))


def is_limit_text(*parts: str | None) -> bool:
    """True if any text fragment looks like a usage/rate-limit block message."""
    text = " ".join(p for p in parts if p).lower()
    return any(m in text for m in _LIMIT_MARKERS)


_AUTH_MARKERS = (
    "authentication required", "not logged in", "not authenticated",
    "agent login", "cursor_api_key", "unauthorized", "invalid api key",
    "please log in", "please login", "401 unauthorized", "status 401",
)


def is_auth_error(*parts: str | None) -> bool:
    """True if a fragment looks like the agent CLI refusing for lack of auth."""
    text = " ".join(p for p in parts if p).lower()
    return any(m in text for m in _AUTH_MARKERS)


def _usage_input_tokens(usage: object) -> float | None:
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


def _context_line(used: float | None, window: float | None) -> str:
    if used is None or not window:
        return "📚 context: unavailable"
    try:
        pct = min(999, (float(used) / float(window)) * 100)
    except (TypeError, ValueError, ZeroDivisionError):
        return "📚 context: unavailable"
    return f"📚 context: {render.ktok(used)} / {render.ktok(window)} ({pct:.0f}%)"


def _window_from_name(model: object) -> int | None:
    """Context window from a model label such as "Grok 4.7 256K Extra High"."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KM])\b", str(model or ""), re.I)
    if not m:
        return None
    return int(float(m.group(1)) * (1000 if m.group(2).upper() == "K" else 1000000))


def _split_model_effort(model: object) -> tuple[str, str]:
    text = str(model or "")
    match = re.search(r"(?:[-_/ ]|^)(low|medium|high|xhigh|max)$", text, re.I)
    if not match:
        return text, ""
    base = text[:match.start()].rstrip("-_/ ")
    return (base, match.group(1).lower()) if base else (text, "")


def add_options(argv: list[str], extra: list[str]) -> list[str]:
    """`argv` with `extra` options added before a final `-- PROMPT` (after it they would be
    read as more prompt text), or at the end when there is none."""
    if len(argv) >= 2 and argv[-2] == "--":
        return argv[:-2] + extra + argv[-2:]
    return argv + extra


def bridge_stdin_argv(argv: list[str], prompt: str) -> list[str] | None:
    """helpers/acp_bridge.py and helpers/codex_bridge.py: `--prompt=TEXT` -> `--prompt-stdin`."""
    end = argv.index("--") if "--" in argv else len(argv)
    for i in range(end):
        if argv[i] == "--prompt=" + prompt:
            return argv[:i] + ["--prompt-stdin"] + argv[i + 1:]
    return None


# --------------------------------------------------------------------------- #
# Base interface
# --------------------------------------------------------------------------- #

class Backend:
    """One agent CLI. Subclasses build its command line and read its stream; the defaults
    here are the free-edition answers (Pro installs models, sessions and usage)."""

    name = "?"
    label = ""                           # display name; "" = name.capitalize()
    color = "🟢"

    def build_argv(self, cfg: Config, prompt: str, cwd: str, session: str | None,
                   st: ChatState) -> list[str]:
        raise NotImplementedError

    def stdin_argv(self, argv: list[str], prompt: str) -> list[str] | None:
        """The same run with `prompt` read from stdin instead of argv, or None when this
        CLI cannot take it there. Only used on Windows when the command line would be
        longer than CreateProcess allows (oscompat.CMDLINE_LIMIT)."""
        return None

    def bin(self, cfg: Config) -> str:
        raise NotImplementedError

    def handle_event(self, o: dict[str, Any], sink: Sink) -> None:
        """Consume one parsed JSON event, updating the sink."""

    def footer(self, sink: Sink, st: ChatState, cfg: Config) -> list[str]:
        """The lines under a finished answer (model, context, limits)."""
        return []

    def footer_basic(self, sink: Sink, st: ChatState, cfg: Config) -> list[str]:
        """Short footer for the free edition: just the model line, no usage fetch."""
        return self.footer(sink, st, cfg)[:1]

    def usage_report(self) -> str:
        """Plan-limits block for the full footer. Implemented by Pro."""
        return ""

    def usage_line(self) -> str:
        """Compact plan-limits line. Implemented by Pro."""
        return ""

    def translate(self, text: str, st: ChatState) -> str:
        """Optionally rewrite the user's text before sending (claude skills)."""
        return text

    def list_models(self, cfg: Config) -> list[Any]:
        """The models the owner can pick. Implemented by Pro."""
        return []

    def list_efforts(self, cfg: Config, model: str) -> list[tuple[str, str]]:
        """[(id, label)] supported by model; empty when the CLI has no effort control."""
        return []

    def effort_label(self, cfg: Config, st: ChatState, model: str) -> str:
        return st.effort_for(self.name) or "default"

    def effort_note(self, model: str) -> str:
        """One line about how this agent picks the effort."""
        return "Effort uses this agent's model default."

    def list_sessions(self, cwd: str, limit: int = 10) -> list[tuple[str, float, str]]:
        """[(id, epoch_seconds, preview)] newest-first."""
        return []

    def menu_extras(self, cwd: str, st: ChatState) -> list[Any]:
        """Extra '/' menu commands when this backend is active (e.g. claude skills)."""
        return []

    def limits_message(self, cfg: Config, st: ChatState) -> str:
        """Text for /limits."""
        return f"{self.color} {self.name} - no usage endpoint available."

    def limit_reset_epoch(self, cfg: Config) -> float:
        """Best-effort epoch (secs) when a hit usage limit resets, else 0.0.
        Used to schedule auto-continue; 0.0 means 'unknown - offer manual only'."""
        return 0.0

    def login_argv(self, cfg: Config) -> list[str] | None:
        """Command that starts a headless login printing a URL, or None when the
        CLI has no such flow (then we can only tell the user to log in on the box)."""
        return None

    def auth_status(self, cfg: Config) -> tuple[bool, str]:
        """(ok, human_text) for the CLI's current authentication."""
        return True, ""

    def last_output(self, cwd: str, session_id: str) -> str:
        """Last assistant message of a session (shown on /resume). '' if unavailable."""
        return ""


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
