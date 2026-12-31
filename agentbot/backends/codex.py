"""Codex adapter."""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

from .. import helpers, oscompat
from .base import Backend, _cmd_block, _context_line, _note_paths, bridge_stdin_argv, is_auth_error

BRIDGE = helpers.path("codex_bridge")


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
            r = subprocess.run(oscompat.resolve_argv([cfg.codex_bin, "login", "status"]),
                               capture_output=True, text=True, timeout=20,
                               **oscompat.run_kwargs())
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return False, f"couldn't run {cfg.codex_bin} login status: {e}"
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        return r.returncode == 0 and not is_auth_error(out), out[:300]

    @staticmethod
    def live_approvals(cfg):
        """Ask the owner while Codex runs (helpers/codex_bridge.py over `codex app-server`).
        The bridge always starts the thread with sandbox `workspace-write` and approval
        policy `on-request`, so the OS sandbox stays on with TG_AGENT_SANDBOX=1 too; only
        what must leave the sandbox is asked about. App-server threads are normal Codex
        sessions (same id, same rollout in ~/.codex/sessions, checked with codex-cli
        0.175.0), so sessions from `codex exec` resume here and the other way round."""
        return bool(getattr(cfg, "approvals", False))

    @staticmethod
    def approval_argv(argv, socket_path, key):
        """Point the bridge at the bot's approvals socket (no-op for `exec` runs)."""
        if BRIDGE not in argv or "--" not in argv:
            return argv
        i = argv.index("--")
        return argv[:i] + ["--approval-socket", socket_path, "--approval-key", key] + argv[i:]

    def build_argv(self, cfg, prompt, cwd, session, st):
        if self.live_approvals(cfg):
            # one token: argparse would read a prompt like "-x" as an option
            argv = [sys.executable, BRIDGE, "--cwd", cwd or ".", "--prompt=" + prompt]
            if st.allow_all_once:
                argv.append("--auto-allow")
            if st.model_for("codex").strip():
                argv += ["--model", st.model_for("codex").strip()]
            if st.effort_for("codex").strip():
                argv += ["--effort", st.effort_for("codex").strip()]
            if session:
                argv += ["--resume", session]
            return argv + ["--", cfg.codex_bin, "app-server"]
        argv = [cfg.codex_bin, "exec"]
        if session:
            argv += ["resume", session]
        if getattr(cfg, "approvals", False) and not st.allow_all_once and \
                not getattr(cfg, "sandbox", False):
            # writes inside the project; anything needing approval is declined by `exec`
            # and reported to the owner, who can allow it for the next run
            argv += ["--json", "-c", 'sandbox_mode="workspace-write"',
                     "-c", 'approval_policy="on-request"']
        elif getattr(cfg, "sandbox", False) and not st.allow_all_once:
            # Codex's own sandbox: writes only inside the project, no network; never
            # stop for approval (nobody is at the keyboard to answer)
            argv += ["--json", "-c", 'sandbox_mode="workspace-write"',
                     "-c", 'approval_policy="never"']
        else:
            argv += ["--json", "--dangerously-bypass-approvals-and-sandbox"]
        model = st.model_for("codex").strip()
        if model:
            argv += ["-m", model]
        effort = st.effort_for("codex").strip()
        if effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        # `--`: a prompt that starts with "-" ("-v", "--help", "- fix the list") is text,
        # never one of `codex exec`'s options
        argv += ["--", prompt]
        return argv

    def stdin_argv(self, argv, prompt):
        """The bridge reads `--prompt-stdin`; `codex exec ... -- -` reads the prompt from stdin."""
        if BRIDGE in argv:
            return bridge_stdin_argv(argv, prompt)
        if len(argv) > 2 and argv[1] == "exec" and argv[-1] == prompt:
            return argv[:-1] + ["-"]
        return None

    def handle_event(self, o, sink):
        self._capture_status(o, sink)
        t = o.get("type")
        if t == "thread.started":
            sink.session = o.get("thread_id") or sink.session
        elif t == "item.started":
            it = o.get("item", {})
            if it.get("type") == "command_execution":
                sink.event("tool", name="Bash", input={"command": it.get("command", "")})
                sink.emit(_cmd_block("Bash", it.get("command", "")))
        elif t == "item.completed":
            it = o.get("item", {})
            itype = it.get("type")
            status = str(it.get("status") or "")
            out = str(it.get("aggregated_output") or "")
            if itype == "command_execution" and status == "denied":
                # the owner said no while it ran (bridge): nothing to offer afterwards
                sink.emit(f"⚠️ denied by the owner: {str(it.get('command') or '')[:160]}")
            elif itype == "command_execution" and (status == "declined" or (
                    status == "failed" and "approval" in out.lower())):
                what = str(it.get("command") or "command")
                sink.blocked.append(what)
                sink.event("tool_result", ok=False, text=f"not allowed: {what[:160]}")
                sink.emit(f"⛔ not allowed: {what[:160]}")
            elif itype == "command_execution" and it.get("exit_code") not in (None, 0):
                tail = out.strip().replace("\n", " ")[-200:]
                sink.event("tool_result", ok=False,
                           text=f"exit {it.get('exit_code')}" + (f": {tail}" if tail else ""))
                sink.emit(f"  ↳ exit {it.get('exit_code')}" + (f": {tail}" if tail else ""))
            elif itype == "agent_message":
                txt = it.get("text", "")
                if txt.strip():
                    sink.emit(txt)                # stream in place, like a terminal
                    sink.partial += txt
                    sink.answer = txt
            elif itype == "reasoning":
                sink.hint("💭 thinking…")
            elif itype == "file_change" and status == "denied":
                paths = ", ".join(str(c.get("path", "")) for c in (it.get("changes") or [])
                                  if isinstance(c, dict))
                sink.emit("⚠️ denied by the owner: ✏️ " + paths[:120])
            elif itype == "file_change":
                changes = [c for c in (it.get("changes") or []) if isinstance(c, dict)]
                for ch in changes:
                    # reported after the change: "add" is a new file, update/delete an
                    # existing one; no kind, no guess
                    kind = ch.get("kind")
                    _note_paths(sink, ch, existed=None if not kind else kind != "add")
                paths = ", ".join(c.get("path", "") for c in changes)
                sink.event("tool", name="Edit", input={"paths": [str(c.get("path", ""))
                                                                  for c in changes]})
                sink.emit("✏️ " + paths[:120])
            elif itype == "mcp_tool_call":
                sink.event("tool", name=f"{it.get('server')}/{it.get('tool')}", input={})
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
        return sink.model or st.model_for("codex") or _codex_config_value("model") or "(default)"

    def _used_effort(self, sink, st, model):
        if sink.effort:
            return sink.effort
        if st.effort_for("codex"):
            return st.effort_for("codex")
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
        cache = self.__dict__.setdefault("_session_paths", {})
        hit = cache.get(sid)
        if hit and os.path.isfile(hit):        # a session file never moves while it is in use
            return hit
        base = os.path.join(os.path.expanduser("~"), ".codex", "sessions")   # native separators
        for root, _dirs, files in os.walk(base):
            for fn in files:
                if fn.endswith(".jsonl") and sid in fn:
                    if len(cache) > 256:
                        cache.clear()
                    cache[sid] = os.path.join(root, fn)
                    return cache[sid]
        return ""


    def effort_label(self, cfg, st, model):
        if st.effort_for("codex"):
            return st.effort_for("codex")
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
    except (OSError, ValueError, TypeError, OverflowError):
        return ""
    rel = float(epoch) - time.time()     # not reset.timestamp(): Windows refuses early dates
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
