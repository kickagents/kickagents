"""Cursor agent adapter."""

import hashlib
import os
import re
import subprocess
import sys

from .. import helpers, oscompat, render
from .base import (
    Backend,
    _cmd_block,
    _emit_tool,
    _note_paths,
    _short_input,
    _split_model_effort,
    _usage_input_tokens,
    _window_from_name,
    bridge_stdin_argv,
    is_auth_error,
)

BRIDGE = helpers.path("acp_bridge")


def _own_effort(model) -> str:
    """The effort a Cursor model id names itself ("" for a family): grok-4.7-medium,
    grok-4.7-medium-fast, claude-4.6-opus-high-thinking, muse-ember-1.1-minimal."""
    text = re.sub(r"(-fast|-thinking)+$", "", str(model or ""))
    suffix = _split_model_effort(text)[1]
    if suffix:
        return suffix
    match = re.search(r"-(minimal|none)$", text, re.I)
    return match.group(1).lower() if match else ""


def _turn_tokens_line(used, window):
    """Cursor reports the tokens of the whole turn (every model call added up), not how
    full the context is, so a percentage of the window would be wrong (it showed 521%)."""
    if used is None:
        return "📚 context: unavailable"
    tail = f" · window {render.ktok(window)}" if window else ""
    return f"📚 tokens this turn: {render.ktok(used)}{tail}"


class CursorBackend(Backend):
    name = "cursor"
    color = "🟣"

    def __init__(self):
        self._usage = {"ts": 0.0, "data": None}
        self._effort_variants = {}

    def bin(self, cfg):
        return cfg.cursor_bin

    @staticmethod
    def live_approvals(cfg):
        """Ask the owner while Cursor runs (ACP bridge). Not with the OS sandbox: `acp` does
        not apply `--sandbox` (checked with cursor-agent 2026.12.04), so the sandboxed
        setup keeps the `-p` path where the sandbox is enforced."""
        return bool(getattr(cfg, "approvals", False)) and not getattr(cfg, "sandbox", False)

    def _model_arg(self, st):
        model = st.model_for("cursor").strip()
        if model == "auto":                 # Cursor picks the model: no effort suffix either
            return ""
        effort = st.effort_for("cursor")
        # older choices: a family plus an effort. A full variant (grok-4.7-medium) already
        # names its effort: adding it again made an unknown model (grok-4.7-medium-medium).
        if model and effort and not _own_effort(model):
            model = self._effort_variants.get((model, effort), f"{model}-{effort}")
        return model if model and model != "auto" else ""

    @staticmethod
    def restore_file(cfg):
        """Where the ACP bridge remembers the owner's Cursor default model while the bot's
        choice replaces it (see helpers/acp_bridge.py); '' when the bot has no folder of its own."""
        base = getattr(cfg, "log_path", "") or getattr(cfg, "secrets_path", "")
        if not base:
            return ""
        return os.path.join(os.path.dirname(os.path.realpath(os.path.expanduser(base))),
                            "cursor-default-model.json")

    @staticmethod
    def session_store(session, cwd):
        """Where Cursor keeps a session: 'acp' (made over ACP), 'chat' (made by `-p` or the
        IDE), or '' if unknown. The two kinds cannot load each other's history, so a
        session picked from /resume must continue the way it was made."""
        if not session or "/" in session or os.sep in session or session.startswith("."):
            return ""
        home = os.path.expanduser("~/.cursor")
        if os.path.isdir(os.path.join(home, "acp-sessions", session)):
            return "acp"
        digest = hashlib.md5(os.path.realpath(cwd or ".").encode()).hexdigest()
        if os.path.isdir(os.path.join(home, "chats", digest, session)):
            return "chat"
        return ""

    def build_argv(self, cfg, prompt, cwd, session, st):
        store = self.session_store(session, cwd)
        live = self.live_approvals(cfg)
        if (live and store != "chat") or (store == "acp" and not getattr(cfg, "sandbox", False)):
            # one ACP session for every turn: "allow everything" (once, or as the setting)
            # auto-answers the prompts instead of switching to `-p --force` (ACP and `-p`
            # sessions do not share history)
            # one token: argparse would read a prompt like "-x" as an option
            argv = [sys.executable, BRIDGE, "--cwd", cwd or ".", "--prompt=" + prompt]
            if st.allow_all_once or not live:
                argv.append("--auto-allow")
            model = self._model_arg(st)
            if model:
                argv += ["--model", model]
            restore = self.restore_file(cfg)
            if restore:
                argv += ["--restore-file", restore]
            if session:
                argv += ["--resume", session]
            # --trust: the owner picked this folder as a project; without it a fresh machine
            # fails with "Workspace Trust Required" (the `-p` runs below pass it too)
            return argv + ["--", cfg.cursor_bin, "acp", "--trust"]
        # `-p` is a flag, the prompt is positional: last, after `--` (see ClaudeBackend)
        argv = [cfg.cursor_bin, "-p", "--output-format", "stream-json"]
        if getattr(cfg, "approvals", False) and not st.allow_all_once:
            argv += ["--trust"]       # not allowlisted -> rejected, the owner is asked after
        else:
            argv += ["--force"]
        if getattr(cfg, "sandbox", False):        # commands still auto-run, but sandboxed
            argv += ["--sandbox", "enabled"]
        model = self._model_arg(st)
        if model:
            argv += ["--model", model]
        if session:
            argv += ["--resume", session]
        return argv + ["--", prompt]

    def stdin_argv(self, argv, prompt):
        """Only the ACP bridge (`--prompt-stdin`); `cursor-agent -p` needs its argument."""
        return bridge_stdin_argv(argv, prompt) if BRIDGE in argv else None

    @staticmethod
    def approval_argv(argv, socket_path, key):
        """Point the ACP bridge at the bot's approvals socket (no-op for `-p` runs)."""
        if BRIDGE not in argv or "--" not in argv:
            return argv
        i = argv.index("--")
        return argv[:i] + ["--approval-socket", socket_path, "--approval-key", key] + argv[i:]

    def handle_event(self, o, sink):
        self._capture_status(o, sink)
        if o.get("session_id"):
            sink.session = o["session_id"]
        t = o.get("type")
        if t == "assistant":
            # with --stream-partial-output every delta comes as an assistant event with a
            # timestamp_ms, then the whole message once more without one: skip that copy
            # (recorded: tests/fixtures/streams/cursor-partial.jsonl, CORE-E2E-24)
            delta = "timestamp_ms" in o
            for c in o.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    sink.cursor_deltas = ""
                    _emit_tool(sink, c.get("name"), c.get("input", {}))
                elif c.get("type") == "text":
                    text = c.get("text") or ""
                    if delta:                     # whitespace deltas count too ("\n\n")
                        sink.cursor_deltas += text
                    elif sink.cursor_deltas and _squash(text) == _squash(sink.cursor_deltas):
                        sink.cursor_deltas = ""
                        continue
                    else:
                        sink.cursor_deltas = ""
                    if text.strip():
                        sink.emit(text)           # stream in place, like a terminal
                        sink.partial += text
        elif t == "tool_call":
            sink.cursor_deltas = ""               # a tool call ends the text segment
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
        if isinstance(event.get("fast"), bool):
            sink.fast = event["fast"]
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
            label = kind[:-8] if kind.endswith("ToolCall") else (kind or "tool")
            sink.event("tool", name="Bash" if kind == "shellToolCall" else label, input=args)
            if kind == "shellToolCall" and str(args.get("command", "")).strip():
                sink.emit(_cmd_block("Bash", args["command"]))
            else:
                sink.emit(f"🔧 {label} {_short_input(args)}".rstrip())
        elif sub == "completed":
            res = body.get("result") if isinstance(body.get("result"), dict) else {}
            denied = res.get("rejected") or res.get("permissionDenied")
            if isinstance(denied, dict):
                what = str(denied.get("command") or denied.get("path") or args.get("command")
                           or args.get("path") or kind)
                sink.blocked.append(what)
                sink.event("tool_result", ok=False, text=f"not allowed: {what[:160]}")
                sink.emit(f"⛔ not allowed: {what[:160]}")
                return
            # a non-zero shell exit lands under result.failure (result.success is
            # the happy path); surface it so a failing command isn't silent.
            detail = res.get("failure") or res.get("success") or {}
            code = detail.get("exitCode") if isinstance(detail, dict) else None
            if code not in (None, 0):
                err = (detail.get("stderr") or "").strip().replace("\n", " ")[:200]
                sink.event("tool_result", ok=False, text=f"exit {code}" + (f": {err}" if err else ""))
                sink.emit(f"  ↳ exit {code}" + (f": {err}" if err else ""))
            elif res.get("error"):
                sink.event("tool_result", ok=False, text=str(res["error"])[:200])
                sink.emit(f"  ⚠️ {str(res['error'])[:200]}")

    def _model_line(self, sink, st, cfg):
        model = sink.model or st.model_for("cursor") or "auto"
        effort = sink.effort or self.effort_label(cfg, st, model)
        speed = " · fast" if sink.fast else ""
        return f"🧠 model: {model} · effort: {effort}{speed}"

    def footer_basic(self, sink, st, cfg):
        return [self._model_line(sink, st, cfg)]

    def footer(self, sink, st, cfg):
        model = sink.model or st.model_for("cursor") or "auto"
        used = (sink.last_usage or {}).get("input_tokens")
        window = sink.context_window or _window_from_name(model)
        return [self._model_line(sink, st, cfg),
                _turn_tokens_line(used, window),
                # progress-bar block, falling back to the compact line then a notice
                self.usage_report() or self.usage_line() or "📊 limits: unavailable"]

    def effort_label(self, cfg, st, model):
        # a model that names its own effort runs with it, whatever effort is saved
        return _own_effort(model) or st.effort_for("cursor") or "managed by Cursor"


    def login_argv(self, cfg):
        return [cfg.cursor_bin, "login"]

    def auth_status(self, cfg):
        try:
            r = subprocess.run(oscompat.resolve_argv([cfg.cursor_bin, "status"]),
                               capture_output=True, text=True, timeout=20,
                               **oscompat.run_kwargs())
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return False, f"couldn't run {cfg.cursor_bin} status: {e}"
        out = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0 and not is_auth_error(out)
        return ok, out.strip()[:300]


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #


def _squash(text):
    """Text without any whitespace: the repeated full message may space it differently."""
    return "".join(str(text).split())
