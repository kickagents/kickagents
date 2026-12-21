"""Claude Code adapter."""

import json
import os
import re
import subprocess
import time

from .. import config as _config
from .. import oscompat
from .base import Backend, _context_line, _emit_tool, _usage_input_tokens


def _family(model):
    """'claude-opus-5-5[1m]' -> 'opus'; a model of no known family -> ''."""
    m = re.search(r"(opus|sonnet|haiku|fable)", str(model or "").lower())
    return m.group(1) if m else ""


class ClaudeBackend(Backend):
    name = "claude"
    color = "🟢"

    def __init__(self):
        self._models = {"ts": 0.0, "data": None}
        self.seen_models = {}           # family ("opus") -> exact model Claude ran ("claude-opus-5-5")
        # Latest `rate_limit_event` per rateLimitType, as printed by the official CLI
        # (plus `seen_at`). Pro renders plan limits from it; nothing is fetched.
        self.rate_limit_info = {}

    def bin(self, cfg):
        return cfg.claude_bin

    def build_argv(self, cfg, prompt, cwd, session, st):
        # `-p` is a flag and the prompt is the positional argument; it goes last, after
        # `--`, so a prompt like "-v" or "--help" is text, never an option (also not one
        # more value of the list options --add-dir / --allowedTools)
        argv = [cfg.claude_bin, "-p", "--output-format", "stream-json",
                "--verbose", "--permission-mode", cfg.permission_mode]
        if st.model_for("claude"):
            argv += ["--model", st.model_for("claude")]
        effort = st.effort_for("claude").strip()
        if effort:
            argv += ["--effort", effort]
        if cfg.tg_style.strip():
            argv += ["--append-system-prompt", cfg.tg_style]
        if session:
            argv += ["--resume", session]
        uploads = _config.upload_dir()
        if os.path.isdir(uploads):        # files the owner sent: read without asking
            argv += ["--add-dir", uploads]
        if cfg.allowed_tools.strip():
            argv += ["--allowedTools"] + cfg.allowed_tools.split()
        if cfg.disallowed_tools.strip():
            argv += ["--disallowedTools"] + cfg.disallowed_tools.split()
        if cfg.max_budget_usd.strip():
            argv += ["--max-budget-usd", cfg.max_budget_usd.strip()]
        return argv + ["--", prompt]

    def stdin_argv(self, argv, prompt):
        """`claude -p` without a prompt argument reads the prompt from stdin."""
        if argv[-2:] == ["--", prompt]:
            return argv[:-2]
        for i in range(len(argv) - 1):           # the older form: `-p PROMPT`
            if argv[i] == "-p" and argv[i + 1] == prompt:
                return argv[:i + 1] + argv[i + 2:]
        return None

    def handle_event(self, o, sink):
        if o.get("session_id"):
            sink.session = o["session_id"]
        t = o.get("type")
        if t == "assistant":
            # the context right now is what the LAST API call read; the result's usage is
            # a sum over every call of the turn (it showed 1031.7k of a 1000k window)
            used = _usage_input_tokens(o.get("message", {}).get("usage"))
            if used:
                sink.last_usage = {"input_tokens": used}
                sink.call_usage = True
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
                sink.model = o["model"]           # what this turn really runs on
                if o.get("subtype") == "init":
                    sink.init_model = o["model"]
                    self.seen_models[_family(o["model"])] = o["model"]
            self._system_event(o, sink)
        elif t == "rate_limit_event":
            info = o.get("rate_limit_info") or {}
            if info.get("rateLimitType"):
                sink.usage[info["rateLimitType"]] = info
                self.rate_limit_info[info["rateLimitType"]] = dict(info, seen_at=time.time())
        elif t == "result":
            if sink.stale_turns:
                # Claude's own turn for a notice from an earlier run (a background task
                # that a Stop ended): the user's turn follows in the same stream. Ending
                # here lost the user's task and killed Claude while it answered.
                sink.stale_turns -= 1
                sink.session = o.get("session_id") or sink.session
                return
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
            if used is not None and not sink.call_usage:
                sink.last_usage = {"input_tokens": used}
        # modelUsage counts every model of the whole session: after a switch the old
        # model can still have the most tokens. The turn's own model is the one init named.
        model_usage = result.get("modelUsage") or result.get("model_usage") or {}
        candidates = []
        model_items = model_usage.items() if isinstance(model_usage, dict) else ()
        for model, data in model_items:
            if not isinstance(data, dict):
                continue
            mine = bool(sink.init_model) and model.split("[")[0] == sink.init_model.split("[")[0]
            candidates.append((mine, _usage_input_tokens(data) or 0, model, data))
        if candidates:
            _mine, _score, model, data = max(candidates, key=lambda item: item[:2])
            sink.model = sink.init_model or model
            window = data.get("contextWindow") or data.get("context_window")
            if window:
                sink.context_window = window
            used = _usage_input_tokens(data)
            if used is not None and not sink.call_usage:
                sink.last_usage = {"input_tokens": used}
        sink.effort = result.get("effort") or sink.effort

    @staticmethod
    def _system_event(o, sink):
        """Claude's control channel: API retries and the native background-task
        protocol (start -> notification callback -> the agent's follow-up turn)."""
        sub = o.get("subtype")
        if sub == "init":
            sink.inits += 1
        elif sub == "task_notification" and not sink.inits:
            # before our turn even started: a notice about a task of an earlier run.
            # Claude answers it in a turn of its own first (one extra result).
            sink.stale_turns += 1
        if sub == "api_retry":
            if not sink.retried:                  # once per turn; retries repeat a lot
                sink.retried = True
                sink.emit("⏳ Anthropic API busy or unreachable - retrying…")
        elif sub == "task_started" and o.get("is_backgrounded") is False:
            # Claude also reports an ordinary foreground command as a task (seen with its
            # PowerShell tool on Windows); it is not a background task the turn waits for
            sink.fg_tasks.add(o.get("task_id"))
        elif sub == "task_notification" and o.get("task_id") in sink.fg_tasks:
            sink.fg_tasks.discard(o.get("task_id"))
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
        model = sink.model or st.model_for("claude") or "(default)"
        effort = sink.effort or self.effort_label(cfg, st, model)
        return [f"🧠 model: {model} · effort: {effort}"]

    def footer(self, sink, st, cfg):
        model = sink.model or st.model_for("claude") or "(default)"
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
        names = dict.fromkeys(builtin, "")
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
            r = subprocess.run(oscompat.resolve_argv([cfg.claude_bin, "auth", "status", "--json"]),
                               capture_output=True, text=True, timeout=20,
                               **oscompat.run_kwargs())
        except (OSError, ValueError, subprocess.SubprocessError) as e:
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
