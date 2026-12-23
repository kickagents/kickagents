#!/usr/bin/env python3
"""Run Codex through its app-server so its approval requests reach the owner mid-run.

`codex exec` cannot ask: with `approval_policy="on-request"` it declines whatever needs
approval and the owner can only allow it afterwards, in a new run. `codex app-server`
(JSON-RPC over stdio) sends `item/commandExecution/requestApproval` and
`item/fileChange/requestApproval` instead and waits. This bridge drives one turn over the
app-server, forwards each approval request to the bot over the approvals Unix socket (the
same protocol as approval_mcp.py) and prints the turn as `codex exec --json` lines, so
the bot's Codex adapter reads it unchanged.

The thread runs with sandbox `workspace-write` and approval policy `on-request`: the OS
sandbox stays on, and only what needs to leave it is asked about.

App-server threads are ordinary Codex sessions: the thread id is the session id and the
rollout lands in ~/.codex/sessions like `codex exec` (checked with codex-cli 0.175.0), so
`--resume` works for sessions made either way.

Usage:
  codex_bridge.py --cwd DIR (--prompt TEXT | --prompt-stdin) [--resume ID] [--model M] [--effort E]
                  [--auto-allow] [--approval-socket PATH --approval-key KEY]
                  -- codex app-server

Exit code 0 after `turn.completed`, 1 on an error (the reason goes to stderr).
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

NOT_LOGGED_IN = "Not logged in to Codex (unauthorized). Run `codex login`."
STATUS = {"completed": "completed", "failed": "failed", "declined": "declined",
          "inProgress": "in_progress"}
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
        self.thread = None
        self.turn = None
        self.turn_done = None         # the turn object from turn/completed
        self.items = {}               # item id -> item (for file change approvals)
        self.denied = set()           # item ids the owner denied
        self.error = ""               # last non-retried error message
        self.usage = {}
        self.closed = False

    # -- output (codex exec --json for the bot) --
    def emit(self, obj):
        with self.out_lock:
            self.out.write(json.dumps(obj) + "\n")
            self.out.flush()

    # -- JSON-RPC to the app-server --
    def _write(self, obj):
        with self.write_lock:
            try:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                pass

    def request(self, method, params):
        with self.cond:
            self.next_id += 1
            rid = self.next_id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with self.cond:
            while rid not in self.responses and not self.closed:
                self.cond.wait(1.0)
            return self.responses.pop(rid, {"error": {"message": "codex exited"}})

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
            if "method" in msg and "id" in msg:          # a request from the server
                threading.Thread(target=self.on_request, args=(msg,), daemon=True).start()
            elif "method" in msg:
                self.on_notification(msg["method"], msg.get("params") or {})
            elif "id" in msg:
                with self.cond:
                    self.responses[msg["id"]] = msg
                    self.cond.notify_all()
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    # -- server -> client requests (approvals) --
    def on_request(self, msg):
        rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "item/commandExecution/requestApproval":
            allow = self.decide(params.get("itemId"), "Bash",
                                {"command": str(params.get("command") or "command")})
            result = {"decision": "accept" if allow else "decline"}
        elif method == "item/fileChange/requestApproval":
            allow = self.decide(params.get("itemId"), "Edit",
                                {"file_path": self.paths_of(params.get("itemId"))
                                 or params.get("grantRoot") or "files"})
            result = {"decision": "accept" if allow else "decline"}
        elif method == "item/permissions/requestApproval":
            why = str(params.get("reason") or "more access than the sandbox allows")
            allow = self.decide(params.get("itemId"), "Permissions", {"description": why})
            result = {"permissions": params.get("permissions") or {}} if allow else \
                {"permissions": {}}
        elif method == "execCommandApproval":                    # older protocol
            cmd = params.get("command")
            cmd = " ".join(cmd) if isinstance(cmd, list) else str(cmd or "command")
            allow = self.decide(params.get("callId"), "Bash", {"command": cmd})
            result = {"decision": "approved" if allow else "denied"}
        elif method == "applyPatchApproval":
            files = ", ".join(sorted((params.get("fileChanges") or {}).keys())) or "files"
            allow = self.decide(params.get("callId"), "Edit", {"file_path": files})
            result = {"decision": "approved" if allow else "denied"}
        else:
            self._write({"jsonrpc": "2.0", "id": rid,
                         "error": {"code": -32601, "message": f"method not found: {method}"}})
            return
        self._write({"jsonrpc": "2.0", "id": rid, "result": result})

    def decide(self, item_id, tool, tool_input):
        if self.args.auto_allow:
            return True
        allow, note = ask_bot(self.args.approval_socket, self.args.approval_key, tool,
                              tool_input)
        if not allow:
            self.denied.add(item_id)
            if note:
                print(f"[codex] denied: {note}", file=sys.stderr, flush=True)
        return allow

    def paths_of(self, item_id):
        item = self.items.get(item_id) or {}
        return ", ".join(c.get("path", "") for c in item.get("changes") or []
                         if isinstance(c, dict) and c.get("path"))

    # -- notifications --
    def on_notification(self, method, p):
        if self.turn and p.get("turnId") not in (None, self.turn) and method.startswith("item/"):
            return                                   # another turn (not ours)
        if method == "item/started":
            item = p.get("item") or {}
            self.items[item.get("id")] = item
            if item.get("type") == "commandExecution":
                self.emit({"type": "item.started", "item": {
                    "id": item.get("id"), "type": "command_execution",
                    "command": item.get("command", ""), "status": "in_progress"}})
        elif method == "item/completed":
            self.on_item(p.get("item") or {})
        elif method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage") or {}
            info = {"total_token_usage": snake(usage.get("total")),
                    "last_token_usage": snake(usage.get("last"))}
            if usage.get("modelContextWindow"):
                info["model_context_window"] = usage["modelContextWindow"]
            self.usage = info["total_token_usage"]
            self.emit({"type": "event_msg", "payload": {"type": "token_count", "info": info}})
        elif method == "error":
            if not p.get("willRetry"):
                err = p.get("error") or {}
                self.error = NOT_LOGGED_IN if err.get("codexErrorInfo") == "unauthorized" \
                    else str(err.get("message") or "error")
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            if self.turn is None or turn.get("id") == self.turn:
                with self.cond:
                    self.turn_done = turn
                    self.cond.notify_all()

    def on_item(self, item):
        t, iid = item.get("type"), item.get("id")
        if t == "agentMessage":
            if str(item.get("text") or "").strip():
                self.emit({"type": "item.completed", "item": {
                    "id": iid, "type": "agent_message", "text": item["text"]}})
        elif t == "reasoning":
            self.emit({"type": "item.completed", "item": {"id": iid, "type": "reasoning",
                                                         "text": ""}})
        elif t == "commandExecution":
            status = STATUS.get(item.get("status"), "completed")
            if iid in self.denied:
                status = "denied"                    # the owner said no: not "blocked"
            self.emit({"type": "item.completed", "item": {
                "id": iid, "type": "command_execution", "command": item.get("command", ""),
                "status": status, "exit_code": item.get("exitCode"),
                "aggregated_output": item.get("aggregatedOutput") or ""}})
        elif t == "fileChange":
            status = STATUS.get(item.get("status"), "completed")
            if iid in self.denied:
                status = "denied"
            changes = [{"path": c.get("path", ""), "kind": (c.get("kind") or {}).get("type")
                        if isinstance(c.get("kind"), dict) else c.get("kind")}
                       for c in item.get("changes") or [] if isinstance(c, dict)]
            self.emit({"type": "item.completed", "item": {
                "id": iid, "type": "file_change", "changes": changes, "status": status}})
        elif t == "mcpToolCall":
            self.emit({"type": "item.completed", "item": {
                "id": iid, "type": "mcp_tool_call", "server": item.get("server"),
                "tool": item.get("tool"), "status": STATUS.get(item.get("status"), "")}})

    # -- the run --
    def fail(self, message):
        print(message, file=sys.stderr, flush=True)
        self.emit({"type": "turn.failed", "error": {"message": message}})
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
            print(f"cannot start {self.agent_argv[0]}: {e}", file=sys.stderr, flush=True)
            return 1
        threading.Thread(target=self.reader, daemon=True).start()
        try:
            return self._run()
        finally:
            self.stop()

    def _run(self):
        args = self.args
        cwd = os.path.realpath(args.cwd or os.getcwd())
        r = self.request("initialize", {"clientInfo": {"name": "kickagents", "version": "1"}})
        if "error" in r:
            return self.fail(error_text(r, "initialize"))
        self._write({"jsonrpc": "2.0", "method": "initialized"})
        policy = {"cwd": cwd, "approvalPolicy": "on-request", "sandbox": "workspace-write"}
        if args.model:
            policy["model"] = args.model
        info = None
        if args.resume:
            r = self.request("thread/resume", dict(policy, threadId=args.resume,
                                                   excludeTurns=True))
            if "error" in r:
                if is_auth(r):
                    return self.fail(NOT_LOGGED_IN)
                print(f"[codex] could not resume {args.resume}: "
                      f"{error_text(r, 'thread/resume')}; starting a new one",
                      file=sys.stderr, flush=True)
            else:
                info = r.get("result") or {}
        resumed = info is not None
        if info is None:
            r = self.request("thread/start", policy)
            if "error" in r:
                return self.fail(NOT_LOGGED_IN if is_auth(r) else error_text(r, "thread/start"))
            info = r.get("result") or {}
        self.thread = (info.get("thread") or {}).get("id") or args.resume
        self.emit({"type": "thread.started", "thread_id": self.thread})
        payload = {"model": info.get("model") or args.model}
        if args.effort or info.get("reasoningEffort"):
            payload["effort"] = args.effort or info.get("reasoningEffort")
        self.emit({"type": "turn_context", "payload": payload})
        if args.resume and not resumed:
            self.emit({"type": "item.completed", "item": {
                "type": "agent_message",
                "text": "ℹ️ The previous Codex session could not be reopened, so this is a "
                        "new session."}})
        turn = {"threadId": self.thread, "input": [{"type": "text", "text": args.prompt}]}
        if args.effort:
            turn["effort"] = args.effort
        r = self.request("turn/start", turn)
        if "error" in r:
            return self.fail(NOT_LOGGED_IN if is_auth(r) else error_text(r, "turn/start"))
        with self.cond:
            self.turn = ((r.get("result") or {}).get("turn") or {}).get("id")
            done = self.turn_done
            if done is not None and done.get("id") not in (None, self.turn):
                self.turn_done = done = None
            while self.turn_done is None and not self.closed:
                self.cond.wait(1.0)
            done = self.turn_done
        if done is None:
            return self.fail(self.error or "codex exited before the turn finished")
        status = done.get("status")
        if status == "completed":
            self.emit({"type": "turn.completed", "usage": self.usage})
            return 0
        err = (done.get("error") or {})
        if err.get("codexErrorInfo") == "unauthorized":
            return self.fail(NOT_LOGGED_IN)
        return self.fail(self.error or str(err.get("message") or f"turn {status}"))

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
def snake(usage):
    """App-server token counts (camelCase) -> the rollout's snake_case names."""
    if not isinstance(usage, dict):
        return {}
    names = {"inputTokens": "input_tokens", "cachedInputTokens": "cached_input_tokens",
             "outputTokens": "output_tokens", "reasoningOutputTokens": "reasoning_output_tokens",
             "totalTokens": "total_tokens"}
    return {names.get(k, k): v for k, v in usage.items()}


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
    return f"Codex {where} failed: {err.get('message') or 'error'}"


_AUTH = re.compile(r"unauthorized|not logged in|\blog ?in\b|\b401\b|auth token|access token")


def is_auth(resp):
    # whole words only: a thread id or path that merely contains "401" (codex-sess-14012)
    # is not a login problem
    text = json.dumps(resp.get("error") or {}).lower()
    return bool(_AUTH.search(text))


def read_stdin_prompt(stream=None):
    """The prompt as UTF-8 bytes on stdin (the bot writes it so on every system)."""
    stream = sys.stdin.buffer if stream is None else stream
    return stream.read().decode("utf-8", "replace")


def parse(argv):
    if "--" in argv:
        i = argv.index("--")
        own, agent = argv[:i], argv[i + 1:]
    else:
        own, agent = argv, ["codex", "app-server"]
    ap = argparse.ArgumentParser(prog="codex_bridge")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--prompt-stdin", action="store_true")   # Windows: too long for argv
    ap.add_argument("--resume", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--effort", default="")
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
    return args, agent or ["codex", "app-server"]


def main(argv=None):
    args, agent = parse(sys.argv[1:] if argv is None else argv)
    return Bridge(args, agent).run()


if __name__ == "__main__":
    sys.exit(main())
