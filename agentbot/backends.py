"""Backend adapters: one class per agent (Claude Code, Cursor, Codex).

Each backend localizes everything agent-specific - argv construction, streaming
event parsing and the reply footer - behind a common `Backend` interface, so the
generic runner (agent.py) and the command handlers dispatch polymorphically
instead of branching on the backend name. Model lists, session history, usage and
limits are Pro: `kickagents_pro.agent_data` installs them onto these classes; the
`Backend` defaults below are the free-edition answers.
"""

import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime

from . import render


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
        self.touched = set()             # file paths named by the agent's tools
        self.session = None              # session/thread id (kept even if interrupted)
        self.result = None               # raw result dict (claude/cursor) or truthy marker
        self.usage = {}
        self.last_usage = {}
        self.model = ""
        self.effort = ""
        self.context_window = None
        self.rate_limits = {}
        self.err = None
        self.wrote_hint = False

    def hint(self, text):
        if not self.wrote_hint:
            self.wrote_hint = True
            self.emit(text)


def _cmd_block(label, cmd):
    """Render a shell command as a highlighted code block so it stands out."""
    return f"🔧 {label}\n```sh\n{str(cmd).strip()}\n```"


_PATH_KEYS = ("file_path", "path", "filePath", "target_file", "notebook_path")


def _note_paths(sink, args):
    """Remember file paths a tool call names (used to send files it created)."""
    if isinstance(args, dict):
        for k in _PATH_KEYS:
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                sink.touched.add(v.strip())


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


def is_limit_text(*parts):
    """True if any text fragment looks like a usage/rate-limit block message."""
    text = " ".join(p for p in parts if p).lower()
    return any(m in text for m in _LIMIT_MARKERS)


_AUTH_MARKERS = (
    "authentication required", "not logged in", "not authenticated",
    "agent login", "cursor_api_key", "unauthorized", "invalid api key",
    "please log in", "please login", "401",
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


# --------------------------------------------------------------------------- #
# Base interface
# --------------------------------------------------------------------------- #

class Backend:
    name = "?"
    color = "🟢"

    def build_argv(self, cfg, prompt, cwd, session, st):
        raise NotImplementedError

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


class ClaudeBackend(Backend):
    name = "claude"
    color = "🟢"

    def __init__(self):
        self._models = {"ts": 0.0, "data": None}
        # Latest `rate_limit_event` per rateLimitType, as printed by the official CLI
        # (plus `seen_at`). Pro renders plan limits from it; nothing is fetched.
        self.rate_limit_info = {}

    def bin(self, cfg):
        return cfg.claude_bin

    def build_argv(self, cfg, prompt, cwd, session, st):
        argv = [cfg.claude_bin, "-p", prompt, "--output-format", "stream-json",
                "--verbose", "--permission-mode", cfg.permission_mode]
        if st.claude_model:
            argv += ["--model", st.claude_model]
        effort = st.claude_effort.strip()
        if effort:
            argv += ["--effort", effort]
        if cfg.tg_style.strip():
            argv += ["--append-system-prompt", cfg.tg_style]
        if session:
            argv += ["--resume", session]
        if cfg.allowed_tools.strip():
            argv += ["--allowedTools"] + cfg.allowed_tools.split()
        if cfg.disallowed_tools.strip():
            argv += ["--disallowedTools"] + cfg.disallowed_tools.split()
        if cfg.max_budget_usd.strip():
            argv += ["--max-budget-usd", cfg.max_budget_usd.strip()]
        return argv

    def handle_event(self, o, sink):
        if o.get("session_id"):
            sink.session = o["session_id"]
        t = o.get("type")
        if t == "assistant":
            for c in o.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    _emit_tool(sink, c.get("name"), c.get("input", {}))
                elif c.get("type") == "text" and c.get("text", "").strip():
                    sink.emit(c["text"])          # stream in place, like a terminal
                    sink.partial += c["text"]
        elif t == "user":
            for c in o.get("message", {}).get("content", []):
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                    sink.emit("  ⚠️ tool returned an error")
        elif t == "system":
            if o.get("model"):
                sink.model = o["model"]
            self._system_event(o, sink)
        elif t == "rate_limit_event":
            info = o.get("rate_limit_info") or {}
            if info.get("rateLimitType"):
                sink.usage[info["rateLimitType"]] = info
                self.rate_limit_info[info["rateLimitType"]] = dict(info, seen_at=time.time())
        elif t == "result":
            sink.result = o
            sink.answer = (o.get("result") or "").strip()
            sink.session = o.get("session_id") or sink.session
            self._capture_result_status(o, sink)

    @staticmethod
    def _capture_result_status(result, sink):
        usage = result.get("usage") or {}
        if usage:
            sink.usage.update(usage)
            used = _usage_input_tokens(usage)
            if used is not None:
                sink.last_usage = {"input_tokens": used}
        model_usage = result.get("modelUsage") or result.get("model_usage") or {}
        candidates = []
        model_items = model_usage.items() if isinstance(model_usage, dict) else ()
        for model, data in model_items:
            if not isinstance(data, dict):
                continue
            candidates.append((_usage_input_tokens(data) or 0, model, data))
        if candidates:
            _score, model, data = max(candidates, key=lambda item: item[0])
            sink.model = model
            window = data.get("contextWindow") or data.get("context_window")
            if window:
                sink.context_window = window
            used = _usage_input_tokens(data)
            if used is not None:
                sink.last_usage = {"input_tokens": used}
        sink.effort = result.get("effort") or sink.effort

    @staticmethod
    def _system_event(o, sink):
        """Claude's control channel: API retries and the native background-task
        protocol (start -> notification callback -> the agent's follow-up turn)."""
        sub = o.get("subtype")
        if sub == "api_retry":
            if not sink.retried:                  # once per turn; retries repeat a lot
                sink.retried = True
                sink.emit("⏳ Anthropic API busy or unreachable - retrying…")
        elif sub == "task_started":
            sink.bg_seen = True
            desc = o.get("description") or o.get("task_id") or "task"
            sink.bg_active[o.get("task_id")] = desc
            sink.emit(f"🌀 Background task started: {desc}")
        elif sub == "background_tasks_changed":
            sink.bg_seen = True                   # authoritative current active set
            sink.bg_active = {t.get("task_id"): t.get("description")
                              for t in (o.get("tasks") or []) if t.get("task_id")}
        elif sub == "task_notification":          # the callback: a task finished
            sink.bg_active.pop(o.get("task_id"), None)
            summ = o.get("summary") or f"background task {o.get('status')}"
            sink.emit(f"🔔 {summ}")

    def footer_basic(self, sink, st, cfg):
        model = sink.model or st.claude_model or "(default)"
        effort = sink.effort or self.effort_label(cfg, st, model)
        return [f"🧠 model: {model} · effort: {effort}"]

    def footer(self, sink, st, cfg):
        model = sink.model or st.claude_model or "(default)"
        effort = sink.effort or self.effort_label(cfg, st, model)
        used = (sink.last_usage or {}).get("input_tokens")
        foot = [f"🧠 model: {model} · effort: {effort}",
                _context_line(used, sink.context_window),
                # progress-bar block, falling back to the compact line then a notice
                self.usage_report() or self.usage_line() or "📊 limits: unavailable"]
        r = sink.result or {}
        denials = r.get("permission_denials") or []
        if denials:
            foot.append(f"⚠️ Tools blocked: {len(denials)} ({cfg.permission_mode})")
        cost = r.get("total_cost_usd")
        if cost is not None:
            foot.append(f"💵 ~${cost:.4f} (subscription usage estimate, not billed)")
        return foot

    # --- skills (claude-only) ---
    def discover_skills(self, cwd):
        builtin = ["security-review", "review", "simplify", "init", "deep-research"]
        names = {n: "" for n in builtin}
        roots = [os.path.expanduser("~/.claude/skills"),
                 os.path.join(cwd, ".claude", "skills")]
        for root in roots:
            try:
                for n in sorted(os.listdir(root)):
                    if os.path.isdir(os.path.join(root, n)) and not n.startswith("."):
                        names.setdefault(n, "")
            except OSError:
                pass
        return names

    def skill_menu(self, cwd):
        base = {"cancel", "new", "cursor", "codex", "stop", "reset", "resume",
                "cd", "pwd", "ls", "limits", "model", "whoami", "help", "claude"}
        skillmap, cmds = {}, []
        for name in sorted(self.discover_skills(cwd)):
            tg = name.replace("-", "_").lower()[:32]
            if not tg or tg in base or tg in skillmap:
                continue
            skillmap[tg] = "/" + name
            cmds.append({"command": tg, "description": name[:256]})
        return cmds, skillmap

    def translate(self, text, st):
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            tok = parts[0][1:].lower()
            sm = getattr(st, "skillmap", None) or {}
            if tok in sm:
                return sm[tok] + ((" " + parts[1]) if len(parts) > 1 else "")
        return text

    def menu_extras(self, cwd, st):
        cmds, st.skillmap = self.skill_menu(cwd)
        return cmds


    def login_argv(self, cfg):
        return [cfg.claude_bin, "auth", "login"]

    def auth_status(self, cfg):
        try:
            r = subprocess.run([cfg.claude_bin, "auth", "status", "--json"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"couldn't run {cfg.claude_bin} auth status: {e}"
        try:
            d = json.loads(r.stdout or "{}")
        except (ValueError, TypeError):
            return False, (r.stdout or r.stderr or "").strip()[:300]
        who = d.get("email") or d.get("authMethod") or ""
        return bool(d.get("loggedIn")), (f"logged in as {who}" if d.get("loggedIn")
                                         else "not logged in")


# --------------------------------------------------------------------------- #
# Cursor
# --------------------------------------------------------------------------- #

class CursorBackend(Backend):
    name = "cursor"
    color = "🟣"

    def __init__(self):
        self._usage = {"ts": 0.0, "data": None}
        self._effort_variants = {}

    def bin(self, cfg):
        return cfg.cursor_bin

    def build_argv(self, cfg, prompt, cwd, session, st):
        argv = [cfg.cursor_bin, "-p", prompt, "--output-format", "stream-json", "--force"]
        if getattr(cfg, "sandbox", False):        # commands still auto-run, but sandboxed
            argv += ["--sandbox", "enabled"]
        model = st.cursor_model.strip()
        if model and st.cursor_effort:
            model = self._effort_variants.get(
                (model, st.cursor_effort), f"{model}-{st.cursor_effort}"
            )
        if model and model != "auto":
            argv += ["--model", model]
        if session:
            argv += ["--resume", session]
        return argv

    def handle_event(self, o, sink):
        self._capture_status(o, sink)
        if o.get("session_id"):
            sink.session = o["session_id"]
        t = o.get("type")
        if t == "assistant":
            for c in o.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    _emit_tool(sink, c.get("name"), c.get("input", {}))
                elif c.get("type") == "text" and c.get("text", "").strip():
                    sink.emit(c["text"])          # stream in place, like a terminal
                    sink.partial += c["text"]
        elif t == "tool_call":
            self._tool_call(o, sink)
        elif t == "thinking":
            sink.hint("💭 thinking…")
        elif t == "result":
            sink.result = o
            sink.answer = (o.get("result") or "").strip()
            sink.session = o.get("session_id") or sink.session

    @staticmethod
    def _capture_status(event, sink):
        model = event.get("model") or event.get("model_name")
        if model:
            sink.model = model
        effort = event.get("effort") or event.get("reasoning_effort")
        if effort:
            sink.effort = effort
        usage = event.get("usage") or {}
        if usage:
            sink.usage.update(usage)
            used = _usage_input_tokens(usage)
            if used is not None:
                sink.last_usage = {"input_tokens": used}
        window = event.get("context_window") or event.get("contextWindow")
        if window:
            sink.context_window = window

    @staticmethod
    def _tool_call(o, sink):
        """Render Cursor's tool_call events. Shell commands are the important
        case: showing them (and only then waiting) is what keeps a long-running
        command from looking like a silent hang. Non-zero exits are surfaced."""
        tc = o.get("tool_call") or {}
        kind = next(iter(tc), "")            # e.g. shellToolCall, readToolCall
        body = tc.get(kind) or {}
        args = body.get("args") or {}
        _note_paths(sink, args)
        sub = o.get("subtype")
        if sub == "started":
            if kind == "shellToolCall" and str(args.get("command", "")).strip():
                sink.emit(_cmd_block("Bash", args["command"]))
            else:
                label = kind[:-8] if kind.endswith("ToolCall") else (kind or "tool")
                sink.emit(f"🔧 {label} {_short_input(args)}".rstrip())
        elif sub == "completed":
            res = body.get("result") if isinstance(body.get("result"), dict) else {}
            # a non-zero shell exit lands under result.failure (result.success is
            # the happy path); surface it so a failing command isn't silent.
            detail = res.get("failure") or res.get("success") or {}
            code = detail.get("exitCode") if isinstance(detail, dict) else None
            if code not in (None, 0):
                err = (detail.get("stderr") or "").strip().replace("\n", " ")[:200]
                sink.emit(f"  ↳ exit {code}" + (f": {err}" if err else ""))
            elif res.get("error"):
                sink.emit(f"  ⚠️ {str(res['error'])[:200]}")

    def footer_basic(self, sink, st, cfg):
        model = sink.model or st.cursor_model or "auto"
        effort = sink.effort or self.effort_label(cfg, st, model)
        return [f"🧠 model: {model} · effort: {effort}"]

    def footer(self, sink, st, cfg):
        model = sink.model or st.cursor_model or "auto"
        effort = sink.effort or self.effort_label(cfg, st, model)
        used = (sink.last_usage or {}).get("input_tokens")
        window = sink.context_window or _window_from_name(model)
        return [f"🧠 model: {model} · effort: {effort}",
                _context_line(used, window),
                # progress-bar block, falling back to the compact line then a notice
                self.usage_report() or self.usage_line() or "📊 limits: unavailable"]

    def effort_label(self, cfg, st, model):
        _base, suffix = _split_model_effort(model)
        return st.cursor_effort or suffix or "managed by Cursor"


    def login_argv(self, cfg):
        return [cfg.cursor_bin, "login"]

    def auth_status(self, cfg):
        try:
            r = subprocess.run([cfg.cursor_bin, "status"], capture_output=True,
                               text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"couldn't run {cfg.cursor_bin} status: {e}"
        out = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0 and not is_auth_error(out)
        return ok, out.strip()[:300]


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #

class CodexBackend(Backend):
    name = "codex"
    color = "🟢"

    def bin(self, cfg):
        return cfg.codex_bin

    def login_argv(self, cfg):
        # Device-code flow: prints an approval URL plus a short code to enter on
        # another device. Needs device-code login enabled in ChatGPT settings.
        return [cfg.codex_bin, "login", "--device-auth"]

    def auth_status(self, cfg):
        try:
            r = subprocess.run([cfg.codex_bin, "login", "status"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"couldn't run {cfg.codex_bin} login status: {e}"
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        return r.returncode == 0 and not is_auth_error(out), out[:300]

    def build_argv(self, cfg, prompt, cwd, session, st):
        argv = [cfg.codex_bin, "exec"]
        if session:
            argv += ["resume", session]
        if getattr(cfg, "sandbox", False):
            # Codex's own sandbox: writes only inside the project, no network; never
            # stop for approval (nobody is at the keyboard to answer)
            argv += ["--json", "-c", 'sandbox_mode="workspace-write"',
                     "-c", 'approval_policy="never"']
        else:
            argv += ["--json", "--dangerously-bypass-approvals-and-sandbox"]
        model = st.codex_model.strip()
        if model:
            argv += ["-m", model]
        effort = st.codex_effort.strip()
        if effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        argv += [prompt]
        return argv

    def handle_event(self, o, sink):
        self._capture_status(o, sink)
        t = o.get("type")
        if t == "thread.started":
            sink.session = o.get("thread_id") or sink.session
        elif t == "item.started":
            it = o.get("item", {})
            if it.get("type") == "command_execution":
                sink.emit(_cmd_block("Bash", it.get("command", "")))
        elif t == "item.completed":
            it = o.get("item", {})
            itype = it.get("type")
            if itype == "agent_message":
                txt = it.get("text", "")
                if txt.strip():
                    sink.emit(txt)                # stream in place, like a terminal
                    sink.partial += txt
                    sink.answer = txt
            elif itype == "reasoning":
                sink.hint("💭 thinking…")
            elif itype == "file_change":
                for ch in it.get("changes", []) or []:
                    _note_paths(sink, ch)
                paths = ", ".join(c.get("path", "") for c in it.get("changes", []))
                sink.emit("✏️ " + paths[:120])
            elif itype == "mcp_tool_call":
                sink.emit(f"🔧 {it.get('server')}/{it.get('tool')}")
        elif t == "turn.completed":
            sink.result = True
        elif t in ("turn.failed", "error"):
            sink.err = (o.get("error") or {}).get("message") or o.get("message")

    def footer_basic(self, sink, st, cfg):
        self._hydrate_status_from_session(sink)
        model = self._used_model(sink, st, cfg)
        effort = self._used_effort(sink, st, model)
        return [f"🧠 model: {self._model_label(model)} · effort: {effort or 'unknown'}"]

    def footer(self, sink, st, cfg):
        self._hydrate_status_from_session(sink)
        model = self._used_model(sink, st, cfg)
        effort = self._used_effort(sink, st, model)
        lines = [f"🧠 model: {self._model_label(model)} · effort: {effort or 'unknown'}"]
        lines.append(self._context_status_line(sink, model))
        limits = self._rate_limits_line(sink.rate_limits)
        if limits:
            lines.append(limits)
        else:
            lines.append("📊 limits: unavailable")
        return lines

    def _capture_status(self, o, sink):
        t = o.get("type")
        if t == "turn_context":
            self._capture_model_settings(o.get("payload") or {}, sink)
        elif t == "event_msg":
            payload = o.get("payload") or {}
            kind = payload.get("type")
            if kind == "thread_settings_applied":
                self._capture_model_settings(payload.get("thread_settings") or {}, sink)
            elif kind == "token_count":
                self._capture_token_count(payload, sink)
        elif t == "turn.completed":
            usage = o.get("usage") or {}
            if usage:
                sink.usage.update(usage)

    def _capture_model_settings(self, data, sink):
        model = data.get("model")
        if model:
            sink.model = model
        effort = data.get("effort") or data.get("reasoning_effort")
        if not effort:
            settings = (data.get("collaboration_mode") or {}).get("settings") or {}
            effort = settings.get("reasoning_effort")
        if effort:
            sink.effort = effort

    def _capture_token_count(self, payload, sink):
        info = payload.get("info") or {}
        total = info.get("total_token_usage") or {}
        last = info.get("last_token_usage") or {}
        if total:
            sink.usage.update(total)
        if last:
            sink.last_usage = last
        if info.get("model_context_window"):
            sink.context_window = info["model_context_window"]
        if payload.get("rate_limits"):
            sink.rate_limits = payload["rate_limits"]

    def _hydrate_status_from_session(self, sink):
        if not sink.session:
            return
        if sink.model and sink.effort and sink.context_window and sink.rate_limits:
            return
        path = self._session_file(sink.session)
        if not path:
            return
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 2_000_000))
                tail = f.read().decode("utf-8", "ignore")
        except OSError:
            return
        for line in tail.splitlines():
            try:
                self._capture_status(json.loads(line), sink)
            except json.JSONDecodeError:
                continue

    def _used_model(self, sink, st, cfg):
        return sink.model or st.codex_model or _codex_config_value("model") or "(default)"

    def _used_effort(self, sink, st, model):
        if sink.effort:
            return sink.effort
        if st.codex_effort:
            return st.codex_effort
        configured = _codex_config_value("model_reasoning_effort")
        if configured:
            return configured
        info = _codex_model_info(model)
        return info.get("default_reasoning_level") if info else ""

    def _model_label(self, model):
        info = _codex_model_info(model)
        return info.get("display_name") if info and info.get("display_name") else model

    def _context_status_line(self, sink, model):
        window = sink.context_window
        if not window:
            info = _codex_model_info(model)
            window = info.get("context_window") if info else None
        used = (sink.last_usage or {}).get("input_tokens")
        if used is None and window:
            total = (sink.usage or {}).get("input_tokens")
            if total is not None and total <= window * 1.2:
                used = total
        return _context_line(used, window)

    def _rate_limits_line(self, limits):
        if not isinstance(limits, dict):
            return ""
        by_label = {}
        for key, data in limits.items():
            label = self._rate_limit_label(key, data)
            part = self._format_rate_limit(label, data)
            if part and label not in by_label:
                by_label[label] = part
        order = {"5h": 0, "weekly": 1}
        parts = [part for label, part in sorted(
            by_label.items(), key=lambda item: (order.get(item[0], 99), item[0])
        )]
        return "📊 limits: " + " · ".join(parts) if parts else ""

    @staticmethod
    def _rate_limit_label(key, data):
        minutes = _float_value((data or {}).get("window_minutes")) \
            if isinstance(data, dict) else None
        if minutes:
            if 240 <= minutes <= 360:
                return "5h"
            if 9_000 <= minutes <= 11_000:
                return "weekly"
            if minutes % 1440 == 0:
                return f"{int(minutes // 1440)}d"
            if minutes % 60 == 0:
                return f"{int(minutes // 60)}h"
            return f"{int(minutes)}m"
        reset = _float_value((data or {}).get("resets_at")) \
            if isinstance(data, dict) else None
        if reset and (reset - time.time()) > 6 * 3600:
            return "weekly"
        return {"primary": "5h", "secondary": "weekly"}.get(key, str(key or "limit"))

    @staticmethod
    def _format_rate_limit(label, data):
        if not isinstance(data, dict) or data.get("used_percent") is None:
            return ""
        try:
            pct = float(data["used_percent"])
        except (TypeError, ValueError):
            return ""
        return f"{label} {pct:.0f}%{_reset_epoch_suffix(data.get('resets_at'))}"

    def _session_file(self, session_id):
        sid = str(session_id or "")
        if not sid:
            return ""
        base = os.path.expanduser("~/.codex/sessions")
        for root, _dirs, files in os.walk(base):
            for fn in files:
                if fn.endswith(".jsonl") and sid in fn:
                    return os.path.join(root, fn)
        return ""


    def effort_label(self, cfg, st, model):
        if st.codex_effort:
            return st.codex_effort
        configured = _codex_config_value("model_reasoning_effort")
        if configured:
            return configured
        info = _codex_model_info(model)
        return info.get("default_reasoning_level") if info else "default"


def _codex_config_value(key):
    try:
        with open(os.path.expanduser("~/.codex/config.toml"), encoding="utf-8") as f:
            for line in f:
                m = re.match(rf'^\s*{re.escape(key)}\s*=\s*"([^"]*)"', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def _codex_model_info(model):
    if not model or model == "(default)":
        return {}
    try:
        with open(os.path.expanduser("~/.codex/models_cache.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {}
    for item in data.get("models", []):
        if isinstance(item, dict) and item.get("slug") == model:
            return item
    return {}


def _reset_epoch_suffix(epoch):
    if not epoch:
        return ""
    try:
        reset = datetime.fromtimestamp(float(epoch))
    except (OSError, ValueError, TypeError):
        return ""
    rel = reset.timestamp() - time.time()
    if rel <= 0:
        return f" (resets {reset.strftime('%a %H:%M')})"
    h, m = int(rel // 3600), int((rel % 3600) // 60)
    if h:
        return f" (resets {reset.strftime('%a %H:%M')}, in {h}h {m}m)"
    return f" (resets {reset.strftime('%a %H:%M')}, in {m}m)"


def _float_value(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


REGISTRY = {b.name: b for b in (ClaudeBackend(), CursorBackend(), CodexBackend())}


def get(name):
    return REGISTRY.get(name) or REGISTRY["claude"]
