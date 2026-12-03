"""Cursor agent adapter."""

import json
import subprocess

from .base import Backend, _cmd_block, _note_paths, _emit_tool, _short_input, is_auth_error, _usage_input_tokens, _context_line, _window_from_name, _split_model_effort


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
