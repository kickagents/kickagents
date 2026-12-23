#!/usr/bin/env python3
"""Run Cursor through ACP so its permission prompts reach the owner while the task runs.

`cursor-agent -p` cannot ask: without `--force` it rejects every command that is not on
the allowlist and the owner can only allow it afterwards, in a new run. `cursor-agent acp`
(Agent Client Protocol, JSON-RPC over stdio) sends `session/request_permission` instead and
waits. This bridge speaks ACP to the agent, forwards each permission request to the bot over
the approvals Unix socket (the same protocol as approval_mcp.py) and prints the session
as Cursor `stream-json` lines, so the bot's Cursor adapter reads it unchanged.

Usage:
  acp_bridge.py --cwd DIR (--prompt TEXT | --prompt-stdin) [--resume SID] [--model M] [--auto-allow]
                [--restore-file PATH]
                [--approval-socket PATH --approval-key KEY] -- cursor-agent acp

Models: ACP offers one entry per model family (`grok-4.7[context=256k,...]`) with the
effort and speed the account last used, and rejects anything else. A `-p` id such as
`grok-4.7-low-fast` is mapped to its family; effort and speed stay Cursor's. Choosing a
model over ACP also changes Cursor's default for every later session, so the bridge puts
the owner's default back after the turn. `--restore-file` remembers that default until it
is back, so a run that was killed (Stop) is repaired by the next one.

Exit code 0 after the final `result` line, 1 on an error (the reason goes to stderr).
Standard library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading

# started by file path (sys.executable + this file): make the `agentbot` package importable.
# Only when missing: in a pip install that folder is site-packages, already on the path
# after the standard library, which it must not shadow.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from agentbot import oscompat  # noqa: E402 - after the path set-up above

PROTOCOL_VERSION = 1
NOT_LOGGED_IN = "Authentication required: not logged in to Cursor. Run `agent login`."

# ACP tool kinds -> the Cursor stream-json tool call names the adapter knows
KIND_TO_CALL = {"execute": "shellToolCall", "read": "readToolCall", "edit": "editToolCall",
                "delete": "deleteToolCall", "move": "moveToolCall", "search": "grepToolCall",
                "fetch": "webFetchToolCall", "think": "thinkToolCall"}
NO_ANSWER = "kickagents gave no answer (the bot is busy or restarting): not allowed this time."



class Bridge:
    def __init__(self, args, agent_argv, out=None):
        self.args = args
        self.agent_argv = agent_argv
        self.out = out or sys.stdout
        self.out_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.cond = threading.Condition()
        self.responses = {}
        self.next_id = 0
        self.proc = None
        self.session = None
        self.model = ""
        self.restore_to = ""          # the owner's Cursor default, put back after the turn
        self.loading = False          # session/load replays history: not this turn's output
        self.segment = []             # assistant text since the last tool call
        self.last_text = ""
        self.thinking = False
        self.tools = {}               # toolCallId -> (call name, args)
        self.denied = {}              # toolCallId -> why it was rejected
        self.closed = False

    # -- output (stream-json for the bot) --
    def emit(self, obj):
        if self.session and "session_id" not in obj:
            obj["session_id"] = self.session
        with self.out_lock:
            self.out.write(json.dumps(obj) + "\n")
            self.out.flush()

    def flush_text(self):
        text = "".join(self.segment)
        self.segment = []
        if text.strip():
            self.last_text = text
            self.emit({"type": "assistant",
                       "message": {"role": "assistant", "content": [{"type": "text",
                                                                     "text": text}]}})

    # -- JSON-RPC to the agent --
    def _write(self, obj):
        with self.write_lock:
            try:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                pass

    def request(self, method, params, timeout=None):
        with self.cond:
            self.next_id += 1
            rid = self.next_id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with self.cond:
            while rid not in self.responses and not self.closed:
                self.cond.wait(timeout or 1.0)
            return self.responses.pop(rid, {"error": {"message": "the agent exited"}})

    def reader(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:          # a request from the agent
                threading.Thread(target=self.on_request, args=(msg,), daemon=True).start()
            elif "method" in msg:
                if msg["method"] == "session/update":
                    self.on_update((msg.get("params") or {}).get("update") or {})
            elif "id" in msg:
                with self.cond:
                    self.responses[msg["id"]] = msg
                    self.cond.notify_all()
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    # -- agent -> client requests --
    def on_request(self, msg):
        rid, method = msg.get("id"), msg.get("method")
        if method == "session/request_permission":
            result = self.on_permission(msg.get("params") or {})
            self._write({"jsonrpc": "2.0", "id": rid, "result": result})
        else:
            self._write({"jsonrpc": "2.0", "id": rid,
                         "error": {"code": -32601, "message": f"method not found: {method}"}})

    def on_permission(self, params):
        call = params.get("toolCall") or {}
        options = params.get("options") or []

        def pick(*kinds):
            for kind in kinds:
                for o in options:
                    if o.get("kind") == kind:
                        return {"outcome": {"outcome": "selected", "optionId": o.get("optionId")}}
            return {"outcome": {"outcome": "cancelled"}}

        if self.args.auto_allow:
            return pick("allow_once", "allow_always")
        tool, tool_input = permission_subject(call, self.tools.get(call.get("toolCallId")))
        allow, note = ask_bot(self.args.approval_socket, self.args.approval_key, tool, tool_input)
        if allow:
            return pick("allow_once", "allow_always")
        self.denied[call.get("toolCallId")] = note
        if note:
            print(f"[acp] denied: {note}", file=sys.stderr, flush=True)
        return pick("reject_once", "reject_always")

    # -- session/update notifications --
    def on_update(self, u):
        if self.loading:
            return
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = (u.get("content") or {}).get("text") or ""
            if text:
                self.segment.append(text)
                self.thinking = False
        elif kind == "agent_thought_chunk":
            if not self.thinking:
                self.thinking = True
                self.flush_text()                 # keep the order: words, then thinking
                self.emit({"type": "thinking", "subtype": "delta"})
        elif kind == "tool_call":
            self.flush_text()
            name, args = tool_shape(u)
            self.tools[u.get("toolCallId")] = (name, args)
            self.emit({"type": "tool_call", "subtype": "started", "call_id": u.get("toolCallId"),
                       "tool_call": {name: {"args": args}}})
            if u.get("status") in ("completed", "failed"):
                self.complete(u)
        elif kind == "tool_call_update":
            if u.get("status") in ("completed", "failed"):
                self.complete(u)

    def complete(self, u):
        cid = u.get("toolCallId")
        known = self.tools.pop(cid, None)
        if known is None:
            return
        name, args = known
        raw = u.get("rawOutput") if isinstance(u.get("rawOutput"), dict) else {}
        if cid in self.denied:
            note = self.denied.pop(cid) or ""
            result = {"error": "denied by the owner" if not note or "owner" in note.lower()
                      else f"not allowed: {note}"}
        elif u.get("status") == "failed" and not raw:
            result = {"error": content_text(u) or "failed"}
        elif "exitCode" in raw:
            detail = {"exitCode": raw.get("exitCode"), "stdout": raw.get("stdout", ""),
                      "stderr": raw.get("stderr", "")}
            result = {"success": detail} if raw.get("exitCode") in (0, None) else \
                {"failure": detail}
        else:
            result = {"success": raw}
        self.emit({"type": "tool_call", "subtype": "completed", "call_id": cid,
                   "tool_call": {name: {"args": args, "result": result}}})

    # -- the run --
    def fail(self, message):
        self.flush_text()
        print(message, file=sys.stderr, flush=True)
        return 1

    def run(self):
        args = self.args
        try:
            self.proc = subprocess.Popen(oscompat.resolve_argv(self.agent_argv),
                                         cwd=args.cwd or None, **oscompat.run_kwargs(),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         text=True, encoding="utf-8", errors="replace",
                                         bufsize=1)
        except (OSError, ValueError) as e:
            return self.fail(f"cannot start {self.agent_argv[0]}: {e}")
        threading.Thread(target=self.reader, daemon=True).start()
        try:
            return self._run()
        finally:
            self.restore_default()
            self.stop()

    def _run(self):
        args = self.args
        cwd = os.path.realpath(args.cwd or os.getcwd())
        r = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False}})
        if "error" in r:
            return self.fail(error_text(r, "initialize"))
        loaded = None
        if args.resume:
            self.loading = True
            loaded = self.request("session/load", {"sessionId": args.resume, "cwd": cwd,
                                                   "mcpServers": []})
            self.loading = False
            if "error" in loaded:
                if is_auth(loaded):
                    return self.fail(NOT_LOGGED_IN)
                print(f"[acp] could not load session {args.resume}: "
                      f"{error_text(loaded, 'session/load')}; starting a new one",
                      file=sys.stderr, flush=True)
                loaded = None
            else:
                self.session = args.resume
        info = loaded.get("result") if loaded else None
        if self.session is None:
            r = self.request("session/new", {"cwd": cwd, "mcpServers": []})
            if "error" in r:
                return self.fail(NOT_LOGGED_IN if is_auth(r) else error_text(r, "session/new"))
            info = r.get("result") or {}
            self.session = info.get("sessionId")
            if args.resume:
                self.emit({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "ℹ️ The previous Cursor session could not be "
                                             "reopened, so this is a new session."}]}})
        models = (info or {}).get("models") or {}
        self.choose_model(models.get("currentModelId") or "",
                          models.get("availableModels") or [])
        self.emit(dict({"type": "system", "subtype": "init", "cwd": cwd},
                       **model_status(self.model)))
        r = self.request("session/prompt", {"sessionId": self.session,
                                            "prompt": [{"type": "text", "text": args.prompt}]})
        self.flush_text()
        if "error" in r:
            return self.fail(NOT_LOGGED_IN if is_auth(r) else error_text(r, "session/prompt"))
        stop = (r.get("result") or {}).get("stopReason") or "end_turn"
        self.emit({"type": "result", "subtype": "success", "is_error": False,
                   "result": self.last_text, "stop_reason": stop})
        return 0

    def choose_model(self, current, available):
        """Switch this session to --model (mapped to an ACP family) and plan putting the
        owner's default back. A model Cursor does not offer here is reported, not hidden."""
        self.model = current
        saved = read_restore(self.args.restore_file)      # left by a run that was killed
        home = saved or current
        wanted = self.args.model
        target = ""
        if wanted and wanted != "auto":
            target = match_model(wanted, available)
            if not target:
                self.notice(f"ℹ️ Cursor does not offer the model {wanted} here, so this "
                            f"turn uses {pretty_model(current)}. Pick another one in /model.")
        elif saved:
            target = saved                                # the bot's choice is still active
        failed = False
        if target and target != current:
            write_restore(self.args.restore_file, home)
            r = self.request("session/set_model", {"sessionId": self.session,
                                                   "modelId": target})
            if "error" in r:
                failed = True
                self.notice(f"ℹ️ Cursor did not switch to {pretty_model(target)} "
                            f"({error_text(r, 'set_model')}), so this turn uses "
                            f"{pretty_model(current)}.")
            else:
                self.model = target
        if self.model != home:
            self.restore_to = home        # Cursor's default is the bot's choice until then
        elif saved or failed:
            clear_restore(self.args.restore_file)

    def restore_default(self):
        """Put the owner's Cursor default model back (choosing one over ACP changed it)."""
        target, self.restore_to = self.restore_to, ""
        if not target or not self.session or self.proc is None or self.proc.poll() is not None:
            return
        r = self.request("session/set_model", {"sessionId": self.session, "modelId": target})
        if "error" not in r:
            clear_restore(self.args.restore_file)

    def notice(self, text):
        self.emit({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": text}]}})

    def stop(self):
        p = self.proc
        if p is None:
            return
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()


# -- helpers --
def content_text(u):
    parts = []
    for c in u.get("content") or []:
        inner = c.get("content") if isinstance(c, dict) else None
        if isinstance(inner, dict) and inner.get("text"):
            parts.append(inner["text"])
    return " ".join(parts)


def _path_of(u):
    raw = u.get("rawInput") if isinstance(u.get("rawInput"), dict) else {}
    for key in ("path", "file_path", "filePath", "target_file"):
        if isinstance(raw.get(key), str) and raw[key]:
            return raw[key]
    for loc in u.get("locations") or []:
        if isinstance(loc, dict) and loc.get("path"):
            return loc["path"]
    return ""


def tool_shape(u):
    """ACP tool_call -> (Cursor call name, args)."""
    kind = u.get("kind") or "other"
    raw = u.get("rawInput") if isinstance(u.get("rawInput"), dict) else {}
    title = str(u.get("title") or "").strip()
    if kind == "execute":
        cmd = raw.get("command") or title.strip("`")
        return "shellToolCall", {"command": str(cmd)}
    name = KIND_TO_CALL.get(kind, f"{kind}ToolCall")
    args = {}
    path = _path_of(u)
    if path:
        args["path"] = path
    for key in ("pattern", "query", "url"):
        if isinstance(raw.get(key), str):
            args[key] = raw[key]
    if not args and title:
        args["description"] = title
    return name, args


def permission_subject(call, known):
    """The (tool name, input) the owner is asked about, in the approval card's terms."""
    kind = call.get("kind") or ""
    raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
    title = str(call.get("title") or "").strip()
    if kind == "execute":
        cmd = raw.get("command") or (known[1].get("command") if known else "") or title.strip("`")
        return "Bash", {"command": str(cmd)}
    path = _path_of(call) or (known[1].get("path", "") if known else "")
    if kind in ("edit", "delete", "move"):
        return "Edit", {"file_path": path or title}
    return title or kind or "tool", raw or {"description": title}


def ask_bot(path, key, tool, tool_input):
    """(allow, note) from the bot's approvals socket. No socket: deny."""
    path = path or os.environ.get("KICKAGENTS_APPROVAL_SOCKET", "")
    key = key or os.environ.get("KICKAGENTS_APPROVAL_KEY", "")
    if not path or not key:
        return False, "kickagents approvals are not available here"
    try:
        with oscompat.connect(path) as s:   # Unix socket, or 127.0.0.1 on Windows
            req = {"key": key, "tool_name": tool, "input": tool_input}
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():                 # closed without a decision: not the owner's "no"
            return False, NO_ANSWER
        answer = json.loads(buf.decode("utf-8"))
        if not isinstance(answer, dict):  # `[]`, `null`, `"yes"`: no decision
            raise ValueError("the reply is not a JSON object")
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
        # closed without a decision (reset, broken pipe); a refused connect keeps its reason
        return False, NO_ANSWER
    except (OSError, ValueError) as e:
        return False, f"kickagents could not ask the owner: {e}"
    return bool(answer.get("allow")), answer.get("message") or ""


def error_text(resp, where):
    err = resp.get("error") or {}
    data = err.get("data")
    detail = ""
    if isinstance(data, dict):
        detail = data.get("message") or data.get("details") or ""
    elif isinstance(data, str):
        detail = data
    msg = err.get("message") or "error"
    return f"Cursor {where} failed: {msg}" + (f": {detail}" if detail else "")


def is_auth(resp):
    err = resp.get("error") or {}
    text = json.dumps(err).lower()
    return err.get("code") == -32000 or any(
        m in text for m in ("auth", "login", "log in", "unauthorized", "401"))


def pretty_model(model_id):
    """'grok-4.7[context=256k,reasoning_effort=high]' -> 'grok-4.7'; 'default[]' -> 'auto'."""
    base = (model_id or "").split("[")[0]
    return "auto" if base in ("", "default") else base


def model_params(model_id):
    """'grok-4.7[context=256k,reasoning_effort=high,fast=true]' -> {'context': '256k', ...}"""
    m = re.search(r"\[(.*)\]$", model_id or "")
    out = {}
    for part in (m.group(1).split(",") if m else []):
        key, _, value = part.partition("=")
        if key.strip():
            out[key.strip()] = value.strip()
    return out


def model_status(model_id):
    """The init event fields for the bot's footer: model, effort and speed in use."""
    params = model_params(model_id)
    out = {"model": pretty_model(model_id)}
    effort = params.get("reasoning_effort") or params.get("effort") or params.get("reasoning")
    if effort:
        out["effort"] = effort
    if params.get("fast") in ("true", "false"):
        out["fast"] = params["fast"] == "true"
    return out


FAMILY_WORDS = ("opus", "sonnet", "haiku", "fable")
VARIANT_WORDS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "extra",
                 "fast", "thinking"}


def model_key(model_id):
    """A comparable name of a model family: 'claude-4.6-opus-high-thinking' and
    'claude-opus-4-6[thinking=true,...]' both -> ('claude', 'opus', '4', '6')."""
    words = [w for w in re.split(r"[-._]", (model_id or "").split("[")[0].lower()) if w]
    if words[:1] == ["cursor"]:
        words = words[1:]
    while len(words) > 1 and words[-1] in VARIANT_WORDS:
        words.pop()
    if words[:1] == ["claude"]:
        family = [w for w in words if w in FAMILY_WORDS]
        words = ["claude"] + family + [w for w in words[1:] if w not in FAMILY_WORDS]
    return tuple(words)


def match_model(wanted, available):
    """The ACP model id for a `-p` style id, or '' when Cursor does not offer it."""
    ids = [m.get("modelId") for m in available if isinstance(m, dict) and m.get("modelId")]
    if wanted in ids:
        return wanted
    key = model_key(wanted)
    for mid in ids:
        if model_key(mid) == key:
            return mid
    low = wanted.lower()
    for m in available:
        if isinstance(m, dict) and (m.get("name") or "").lower() == low and m.get("modelId"):
            return m["modelId"]
    return ""


def read_restore(path):
    try:
        with open(path, encoding="utf-8") as f:
            return str(json.load(f).get("model") or "")
    except (OSError, ValueError, AttributeError, TypeError):
        return ""


def write_restore(path, model_id):
    if not path or read_restore(path):
        return                       # keep the oldest: that one is the owner's
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"model": model_id}, f)
    except OSError:
        pass


def clear_restore(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def read_stdin_prompt(stream=None):
    """The prompt as UTF-8 bytes on stdin (the bot writes it so on every system)."""
    stream = sys.stdin.buffer if stream is None else stream
    return stream.read().decode("utf-8", "replace")


def parse(argv):
    if "--" in argv:
        i = argv.index("--")
        own, agent = argv[:i], argv[i + 1:]
    else:
        own, agent = argv, ["cursor-agent", "acp"]
    ap = argparse.ArgumentParser(prog="acp_bridge")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--prompt-stdin", action="store_true")   # Windows: too long for argv
    ap.add_argument("--resume", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--restore-file", default="")
    ap.add_argument("--auto-allow", action="store_true")
    ap.add_argument("--approval-socket", default="")
    ap.add_argument("--approval-key", default="")
    args = ap.parse_args(own)
    if isinstance(args.prompt, list):      # argparse turns `--prompt=--` into []
        args.prompt = "--"
    if args.prompt_stdin:
        args.prompt = read_stdin_prompt()
    elif args.prompt is None:
        args.prompt = os.environ.get("KICKAGENTS_PROMPT", "")
    return args, agent or ["cursor-agent", "acp"]


def main(argv=None):
    args, agent = parse(sys.argv[1:] if argv is None else argv)
    return Bridge(args, agent).run()


if __name__ == "__main__":
    sys.exit(main())
