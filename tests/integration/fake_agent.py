#!/usr/bin/env python3
"""Fake agent CLI for integration tests: plays `claude`, `codex` or `cursor-agent`
(chosen by the executable's name) and prints recorded-style stream-json. Spends no tokens.

The prompt picks a scenario with a marker like `[[scenario:tool]]` (default: echo).
Every run is appended as one JSON line to $FAKE_AGENT_LOG: agent, argv, cwd, prompt.

Scenarios: echo, tool, long, slow, limit, auth, secret, secretfile, file, send, crash, noresult,
perm, permrm, unicode, drip, gate, iserror, sigterm, bgstill.
`unicode` (CORE-E2E-19): an answer of emoji, CJK and an open code block across the 4096
UTF-16 unit limit. `drip` (CORE-E2E-22): one tool step every 0.25 s (`steps=N` in the prompt,
default 24), then the answer. `gate` (CORE-E2E-21, 27): waits until the file $FAKE_AGENT_GATE exists,
then answers. `iserror`, `sigterm`, `bgstill` (CORE-E2E-23): the Claude CLI's rate-limit result
(`is_error: true` with `subtype: success`), a turn cut off by SIGTERM (exit 143, no result)
and "Background tasks still running" on stderr with exit 0.
`perm` (claude only) asks for permission like the real CLI: it starts the MCP server from
--mcp-config and calls the --permission-prompt-tool, then reports the decision.

`cursor-agent acp` (any name, argv `acp`) is an ACP server instead: JSON-RPC over stdio with
session/new, session/load (replays the history first), session/set_model, session/prompt and
`session/request_permission` for `perm`, `permrm` and `block`. Knobs for the bridge tests:
FAKE_ACP_LOAD=fail (session/load errors), FAKE_ACP_AUTH=1 (session/new needs a login),
FAKE_ACP_DEFAULT (a file: Cursor's default model, which session/set_model changes).

`codex app-server` is the Codex app-server instead: initialize, thread/start, thread/resume,
turn/start, then item/* notifications and `item/commandExecution/requestApproval` (perm,
permrm, block) or `item/fileChange/requestApproval` (patch). Knobs: FAKE_CODEX_RESUME=fail,
FAKE_CODEX_AUTH=1 (thread/start is unauthorized), FAKE_CODEX_STORE (history across runs).
"""

import json
import os
import re
import sys
import time

LOG = os.environ.get("FAKE_AGENT_LOG", "")
NAME = os.path.basename(sys.argv[0])
AGENT = "codex" if "codex" in NAME else "cursor" if "cursor" in NAME else "claude"
FAKE_SECRET = "sk-ant-api03-" + "A" * 40


def out(obj):
    print(json.dumps(obj), flush=True)


def parse(argv):
    """(prompt, session) for a run, or (None, None) for helper calls like `--version`."""
    if AGENT == "codex":
        if not argv or argv[0] != "exec":
            return None, None
        session = argv[2] if len(argv) > 2 and argv[1] == "resume" else None
        return argv[-1], session
    if "-p" not in argv:
        return None, None
    # the bot puts the prompt last, after `--` (`-p` is a flag)
    prompt = argv[-1] if "--" in argv else argv[argv.index("-p") + 1]
    session = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    return prompt, session


def log(prompt, session):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"agent": AGENT, "argv": sys.argv[1:], "cwd": os.getcwd(),
                                "prompt": prompt, "session": session, "pid": os.getpid(),
                                "sees_bot_token": "TG_BOT_TOKEN" in os.environ}) + "\n")


# -- one event vocabulary per agent --
def start(session):
    sid = session or f"{AGENT}-sess-{os.getpid()}"
    if AGENT == "codex":
        out({"type": "thread.started", "thread_id": sid})
        out({"type": "turn_context", "payload": {"model": "gpt-fake", "effort": "medium"}})
    else:
        out({"type": "system", "subtype": "init", "session_id": sid, "model": f"{AGENT}-fake-model"})
    return sid


def tool(sid, path):
    if AGENT == "codex":
        out({"type": "item.started", "item": {"type": "command_execution", "command": f"cat {path}"}})
    else:
        out({"type": "assistant", "session_id": sid, "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": path}}]}})


def say(sid, text):
    if AGENT == "codex":
        out({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
    else:
        out({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": text}]}})


def finish(sid, text):
    if AGENT == "codex":
        out({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        out({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    else:
        out({"type": "result", "subtype": "success", "result": text, "session_id": sid,
             "usage": {"input_tokens": 10, "output_tokens": 5}})


def unicode_answer():
    """CORE-E2E-19: emoji (2 UTF-16 units each), CJK and a code block that crosses the
    4096-unit message limit; one line alone is longer than the limit."""
    return ("Unicode start 🌍\n" + "😀" * 1900 + "\n" + "汉字テキスト한국어" * 150 + "\n"
            + "🎉" * 2600 + "\n```python\n" + "".join(f"x{i} = '🚀漢字'\n" for i in range(500))
            + "```\nEND-OF-UNICODE")


def ask_permission(command):
    """Talk to the --mcp-config server the way Claude Code does (JSON-RPC over stdio)."""
    import subprocess
    argv = sys.argv[1:]
    if "--mcp-config" not in argv or "--permission-prompt-tool" not in argv:
        return {"behavior": "deny", "message": "no permission tool configured"}
    cfg = json.loads(argv[argv.index("--mcp-config") + 1])
    tool = argv[argv.index("--permission-prompt-tool") + 1]       # mcp__<server>__<tool>
    _, server_name, tool_name = tool.split("__", 2)
    srv = cfg["mcpServers"][server_name]
    env = dict(os.environ, **srv.get("env", {}))
    p = subprocess.Popen([srv["command"]] + srv.get("args", []), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True, env=env)

    def rpc(mid, method, params):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method,
                                  "params": params}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "fake-claude", "version": "1"}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    tools = rpc(2, "tools/list", {})["result"]["tools"]
    assert any(t["name"] == tool_name for t in tools), tools
    res = rpc(3, "tools/call", {"name": tool_name, "arguments": {
        "tool_name": "Bash", "input": {"command": command}, "tool_use_id": "toolu_1"}})
    p.stdin.close()
    p.wait(5)
    return json.loads(res["result"]["content"][0]["text"])


# -- ACP server mode (cursor-agent acp) --
# ACP model list: one entry per family, like `cursor-agent acp` (id|name)
ACP_MODELS = ["fake-model[effort=high,fast=false]|fake-model",
              "gpt-fake[reasoning=low,fast=true]|gpt-fake"]


def acp_default(new=None):
    """Cursor's default model, shared by every ACP run (FAKE_ACP_DEFAULT keeps it)."""
    path = os.environ.get("FAKE_ACP_DEFAULT")
    if new is not None and path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
    try:
        with open(path or "", encoding="utf-8") as f:
            return f.read().strip() or ACP_MODELS[0].split("|")[0]
    except OSError:
        return new or ACP_MODELS[0].split("|")[0]


class Acp:
    def __init__(self):
        self.next_id = 1000
        self.sessions = {}                    # sid -> list of past prompts

    def send(self, obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def update(self, sid, upd):
        self.send({"jsonrpc": "2.0", "method": "session/update",
                   "params": {"sessionId": sid, "update": upd}})

    def text(self, sid, text):
        for i in range(0, len(text), 7):     # chunked like the real agent
            self.update(sid, {"sessionUpdate": "agent_message_chunk",
                              "content": {"type": "text", "text": text[i:i + 7]}})

    def ask(self, sid, call_id, command):
        """session/request_permission; returns the chosen optionId (or None)."""
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": "session/request_permission",
                   "params": {"sessionId": sid, "toolCall": {
                       "toolCallId": call_id, "title": f"`{command}`", "kind": "execute",
                       "status": "pending", "rawInput": {"command": command}},
                       "options": [{"optionId": "allow-once", "name": "Allow once",
                                    "kind": "allow_once"},
                                   {"optionId": "allow-always", "name": "Allow always",
                                    "kind": "allow_always"},
                                   {"optionId": "reject-once", "name": "Reject",
                                    "kind": "reject_once"}]}})
        while True:
            line = sys.stdin.readline()
            if not line:
                return None
            msg = json.loads(line)
            if msg.get("id") == self.next_id and "method" not in msg:
                return ((msg.get("result") or {}).get("outcome") or {}).get("optionId")

    def shell(self, sid, call_id, command, ask=False, code=0):
        self.update(sid, {"sessionUpdate": "tool_call", "toolCallId": call_id,
                          "title": f"`{command}`", "kind": "execute", "status": "pending",
                          "rawInput": {"command": command}})
        if ask:
            choice = self.ask(sid, call_id, command)
            if choice not in ("allow-once", "allow-always"):
                self.update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                                  "status": "failed", "content": [{"type": "content", "content": {
                                      "type": "text", "text": "Rejected by user"}}]})
                return False
        self.update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                          "status": "completed", "rawOutput": {
                              "exitCode": code, "stdout": "ok\n" if code == 0 else "",
                              "stderr": "" if code == 0 else "boom"}})
        return True

    def prompt(self, sid, text):
        m = re.search(r"\[\[scenario:([a-z]+)\]\]", text)
        scenario = m.group(1) if m else "echo"
        first = text.strip().splitlines()[0][:200]
        if scenario == "crash":
            print("Traceback: fake crash", file=sys.stderr, flush=True)
            sys.exit(2)
        if scenario == "tool":
            self.text(sid, "Let me look.")
            self.update(sid, {"sessionUpdate": "agent_thought_chunk",
                              "content": {"type": "text", "text": "hmm"}})
            self.update(sid, {"sessionUpdate": "tool_call", "toolCallId": "r1",
                              "title": "Read example.py", "kind": "read", "status": "pending",
                              "locations": [{"path": "/tmp/example.py"}]})
            self.update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "r1",
                              "status": "completed", "rawOutput": {"content": "x"}})
            self.shell(sid, "s1", "make test", code=2)
            self.text(sid, "**Done.** The file looks fine.")
        elif scenario in ("perm", "permrm", "block"):
            command = {"perm": "git push origin main", "permrm": "rm -rf build",
                       "block": "touch probe.txt"}[scenario]
            if self.shell(sid, "p1", command, ask=True):
                self.text(sid, f"ran: {command}")
            else:
                self.text(sid, f"I could not run {command}")
        elif scenario == "slow":
            self.text(sid, "working on it…")
            time.sleep(60)
        elif scenario == "memory":
            self.text(sid, "history: " + " | ".join(self.sessions.get(sid, [])))
        else:
            self.text(sid, f"echo: {first}")
        self.sessions.setdefault(sid, []).append(first)

    def serve(self):
        store = os.environ.get("FAKE_ACP_STORE", "")
        if store and os.path.exists(store):
            with open(store, encoding="utf-8") as f:
                self.sessions = json.load(f)
        for line in sys.stdin:
            msg = json.loads(line)
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if method is None:
                continue
            result, error = None, None
            if method == "initialize":
                result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
            elif method == "session/new":
                if os.environ.get("FAKE_ACP_AUTH"):
                    error = {"code": -32000, "message": "Authentication required"}
                else:
                    sid = f"cursor-sess-{os.getpid()}"
                    self.sessions.setdefault(sid, [])
                    result = {"sessionId": sid, "models": {
                        "currentModelId": acp_default(),
                        "availableModels": [{"modelId": m.split("|")[0], "name": m.split("|")[1]}
                                            for m in ACP_MODELS]}}
            elif method == "session/load":
                sid = params.get("sessionId")
                if os.environ.get("FAKE_ACP_LOAD") == "fail" or sid not in self.sessions and \
                        not str(sid).startswith("cursor-sess-"):
                    error = {"code": -32602, "message": "Invalid params",
                             "data": {"message": f"Session {sid} not found"}}
                else:
                    self.sessions.setdefault(sid, [])
                    for old in self.sessions[sid]:       # history replay
                        self.update(sid, {"sessionUpdate": "user_message_chunk",
                                          "content": {"type": "text", "text": old}})
                        self.text(sid, "OLD-REPLAY " + old)
                        self.update(sid, {"sessionUpdate": "tool_call", "toolCallId": "old",
                                          "title": "`ls`", "kind": "execute",
                                          "status": "completed"})
                    result = {"models": {"currentModelId": acp_default()}}
            elif method == "session/set_model":
                if params.get("modelId") in [m.split("|")[0] for m in ACP_MODELS]:
                    acp_default(params["modelId"])     # like Cursor: it is the new default
                    result = {}
                else:
                    error = {"code": -32602, "message": "Invalid params"}
            elif method == "session/prompt":
                sid = params.get("sessionId")
                if LOG:
                    with open(LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"agent": AGENT, "argv": sys.argv[1:],
                                            "cwd": os.getcwd(), "acp": True,
                                            "prompt": params["prompt"][0]["text"],
                                            "session": sid, "pid": os.getpid(),
                                            "sees_bot_token": "TG_BOT_TOKEN" in os.environ})
                                + "\n")
                self.prompt(sid, params["prompt"][0]["text"])
                result = {"stopReason": "end_turn"}
            else:
                error = {"code": -32601, "message": "Method not found"}
            if store:
                with open(store, "w", encoding="utf-8") as f:
                    json.dump(self.sessions, f)
            if mid is not None:
                self.send({"jsonrpc": "2.0", "id": mid,
                           **({"error": error} if error else {"result": result})})
        return 0


# -- Codex app-server mode (codex app-server) --
class AppServer:
    def __init__(self):
        self.next_id = 5000
        self.threads = {}                     # thread id -> list of past prompts
        self.n = 0

    def send(self, obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def note(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def item(self, tid, turn, phase, item):
        self.note(f"item/{phase}", {"threadId": tid, "turnId": turn, "item": item})

    def ask(self, method, params):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        while True:
            line = sys.stdin.readline()
            if not line:
                return None
            msg = json.loads(line)
            if msg.get("id") == self.next_id and "method" not in msg:
                return (msg.get("result") or {}).get("decision")

    def say(self, tid, turn, text):
        self.n += 1
        self.item(tid, turn, "completed", {"type": "agentMessage", "id": f"m{self.n}",
                                           "text": text})

    def command(self, tid, turn, cid, command, ask=False, code=0):
        item = {"type": "commandExecution", "id": cid, "command": command,
                "status": "inProgress", "commandActions": []}
        self.item(tid, turn, "started", item)
        if ask:
            decision = self.ask("item/commandExecution/requestApproval", {
                "threadId": tid, "turnId": turn, "itemId": cid, "command": command,
                "reason": "needs to leave the sandbox", "startedAtMs": 0})
            if decision not in ("accept", "acceptForSession"):
                self.item(tid, turn, "completed", dict(item, status="declined"))
                return False
        self.item(tid, turn, "completed", dict(
            item, status="completed" if code == 0 else "failed", exitCode=code,
            aggregatedOutput="ok" if code == 0 else "boom"))
        return True

    def run_turn(self, tid, turn, text):
        m = re.search(r"\[\[scenario:([a-z]+)\]\]", text)
        scenario = m.group(1) if m else "echo"
        first = text.strip().splitlines()[0][:200]
        if scenario == "crash":
            print("Traceback: fake crash", file=sys.stderr, flush=True)
            sys.exit(2)
        status, error = "completed", None
        if scenario == "tool":
            self.say(tid, turn, "Let me look.")
            self.item(tid, turn, "completed", {"type": "reasoning", "id": "r1", "summary": [],
                                               "content": []})
            self.command(tid, turn, "c1", "make test", code=2)
            ch = {"type": "fileChange", "id": "f1", "status": "completed",
                  "changes": [{"path": "/tmp/example.py", "kind": {"type": "update"},
                               "diff": ""}]}
            self.item(tid, turn, "started", dict(ch, status="inProgress"))
            self.item(tid, turn, "completed", ch)
            self.note("thread/tokenUsage/updated", {"threadId": tid, "turnId": turn,
                      "tokenUsage": {"total": {"inputTokens": 10, "outputTokens": 5,
                                               "cachedInputTokens": 0,
                                               "reasoningOutputTokens": 0, "totalTokens": 15},
                                     "last": {"inputTokens": 10, "outputTokens": 5,
                                              "cachedInputTokens": 0,
                                              "reasoningOutputTokens": 0, "totalTokens": 15},
                                     "modelContextWindow": 272000}})
            self.say(tid, turn, "**Done.** The file looks fine.")
        elif scenario in ("perm", "permrm", "block"):
            command = {"perm": "git push origin main", "permrm": "rm -rf build",
                       "block": "touch probe.txt"}[scenario]
            if self.command(tid, turn, "p1", command, ask=True):
                self.say(tid, turn, f"ran: {command}")
            else:
                self.say(tid, turn, f"I could not run {command}")
        elif scenario == "patch":
            ch = {"type": "fileChange", "id": "f2", "status": "inProgress",
                  "changes": [{"path": "/etc/hosts", "kind": {"type": "update"}, "diff": ""}]}
            self.item(tid, turn, "started", ch)
            decision = self.ask("item/fileChange/requestApproval", {
                "threadId": tid, "turnId": turn, "itemId": "f2", "startedAtMs": 0})
            ok = decision in ("accept", "acceptForSession")
            self.item(tid, turn, "completed", dict(ch, status="completed" if ok else "declined"))
            self.say(tid, turn, "patched" if ok else "patch skipped")
        elif scenario == "slow":
            self.say(tid, turn, "working on it…")
            time.sleep(60)
        elif scenario == "memory":
            self.say(tid, turn, "history: " + " | ".join(self.threads.get(tid, [])))
        elif scenario == "turnauth":
            error = {"message": "Your access token could not be refreshed.",
                     "codexErrorInfo": "unauthorized"}
            self.note("error", {"threadId": tid, "turnId": turn, "willRetry": False,
                                "error": error})
            status = "failed"
        else:
            self.say(tid, turn, f"echo: {first}")
        self.threads.setdefault(tid, []).append(first)
        self.note("turn/completed", {"threadId": tid, "turn": {
            "id": turn, "status": status, "error": error, "items": []}})

    def serve(self):
        store = os.environ.get("FAKE_CODEX_STORE", "")
        if store and os.path.exists(store):
            with open(store, encoding="utf-8") as f:
                self.threads = json.load(f)
        pending = None
        for line in sys.stdin:
            msg = json.loads(line)
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if method is None or mid is None:
                continue
            result, error = None, None
            if method == "initialize":
                result = {"userAgent": "fake-codex/1", "codexHome": "/tmp"}
            elif method == "thread/start":
                if os.environ.get("FAKE_CODEX_AUTH"):
                    error = {"code": -32603, "message": "401 Unauthorized: please log in"}
                else:
                    tid = f"codex-sess-{os.getpid()}"
                    self.threads.setdefault(tid, [])
                    result = {"thread": {"id": tid}, "model": "gpt-fake",
                              "reasoningEffort": "medium", "sandbox": params.get("sandbox"),
                              "approvalPolicy": params.get("approvalPolicy")}
            elif method == "thread/resume":
                tid = params.get("threadId")
                if os.environ.get("FAKE_CODEX_RESUME") == "fail" or (
                        tid not in self.threads and not str(tid).startswith("codex-sess-")):
                    error = {"code": -32600, "message": f"no rollout found for thread id {tid}"}
                else:
                    self.threads.setdefault(tid, [])
                    result = {"thread": {"id": tid}, "model": "gpt-fake",
                              "reasoningEffort": "medium"}
            elif method == "turn/start":
                tid = params.get("threadId")
                text = params["input"][0]["text"]
                if LOG:
                    with open(LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"agent": AGENT, "argv": sys.argv[1:],
                                            "cwd": os.getcwd(), "appserver": True,
                                            "prompt": text, "session": tid,
                                            "pid": os.getpid(), "params": params,
                                            "sees_bot_token": "TG_BOT_TOKEN" in os.environ})
                                + "\n")
                result = {"turn": {"id": f"turn-{os.getpid()}", "status": "inProgress"}}
                pending = (tid, result["turn"]["id"], text)
            else:
                error = {"code": -32601, "message": "Method not found"}
            self.send({"jsonrpc": "2.0", "id": mid,
                       **({"error": error} if error else {"result": result})})
            if pending:
                self.run_turn(*pending)
                pending = None
            if store:
                with open(store, "w", encoding="utf-8") as f:
                    json.dump(self.threads, f)
        return 0


def main():
    if sys.argv[1:2] == ["acp"]:
        return Acp().serve()
    if sys.argv[1:2] == ["app-server"]:
        return AppServer().serve()
    prompt, session = parse(sys.argv[1:])
    if prompt is None:                       # --version, login status, models, ...
        print(f"{AGENT} fake 1.0 (logged in)")
        return 0
    log(prompt, session)
    m = re.search(r"\[\[scenario:([a-z]+)\]\]", prompt)
    scenario = m.group(1) if m else "echo"
    first = prompt.strip().splitlines()[0][:200]

    if scenario == "auth":                   # refuses before any stream starts
        print("Error: Not logged in. Please log in.", file=sys.stderr, flush=True)
        return 1
    if scenario == "stale" and AGENT == "claude":
        # recorded from Claude Code 2.1: after a Stop ended a background task, the next
        # run first reports that task in a turn of its own (an empty result), then runs
        # the user's turn in the same stream
        out({"type": "system", "subtype": "task_notification", "task_id": "bg1",
             "status": "stopped", "summary": "Background command was stopped"})
        sid = start(session)
        finish(sid, "")
        sid = start(sid)
        say(sid, "PINEAPPLE")
        out({"type": "assistant", "session_id": sid, "message": {
            "content": [], "usage": {"input_tokens": 3, "cache_read_input_tokens": 20000}}})
        out({"type": "result", "subtype": "success", "result": "PINEAPPLE", "session_id": sid,
             "usage": {"input_tokens": 9, "cache_read_input_tokens": 900000}})
        return 0
    sid = start(session)
    if scenario == "echo":
        finish(sid, f"echo: {first}")
    elif scenario == "tool":
        tool(sid, "/tmp/example.py")
        say(sid, "reading the file…")
        finish(sid, "**Done.** The file looks fine.")
    elif scenario == "long":
        body = "\n".join(f"line {i:04d} " + "x" * 60 for i in range(150))   # ~10 KB
        finish(sid, body + "\nEND-OF-LONG")
    elif scenario == "slow":
        say(sid, "working on it…")
        time.sleep(60)                        # the test cancels us long before this
        finish(sid, "slow finished")
    elif scenario == "limit":
        finish(sid, "Claude usage limit reached. Your limit will reset at 7pm.")
    elif scenario == "unauth" and AGENT == "codex":   # seen live: logged-out Codex
        msg = ("unexpected status 401 Unauthorized: Missing bearer or basic authentication "
               "in header, url: https://api.example/v1/responses")
        out({"type": "error", "message": msg})
        out({"type": "turn.failed", "error": {"message": msg}})
    elif scenario == "talk":                 # an answer ABOUT errors and limits, not one
        finish(sid, "Your server answers 401 Unauthorized, and its rate limit quota "
                    "resets at noon. Not logged in users see an error page.")
    elif scenario == "secret":
        finish(sid, f"your key is {FAKE_SECRET} keep it safe")
    elif scenario == "file":
        with open("report.txt", "w", encoding="utf-8", newline="\n") as f:
            f.write("generated by the agent\n")
        finish(sid, "I wrote report.txt")
    elif scenario == "send":
        finish(sid, "here you go\n[[send: notes.md]]")
    elif scenario == "secretfile":            # new files that hold credentials
        with open("prod.env", "w", encoding="utf-8", newline="\n") as f:
            f.write("# production\nDB_USER=app\nDB_PASSWORD=hunter2-fake-secret\n")
        with open("id_ed25519", "w", encoding="utf-8", newline="\n") as f:
            f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZS1rZXktbWF0ZXJpYWw=\n"
                    "-----END OPENSSH PRIVATE KEY-----\n")
        finish(sid, "I wrote prod.env and a deploy key")
    elif scenario == "crash":
        print("Traceback: fake crash", file=sys.stderr, flush=True)
        return 2
    elif scenario in ("perm", "permrm"):
        command = "git push origin main" if scenario == "perm" else "rm -rf build"
        out({"type": "assistant", "session_id": sid, "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}})
        decision = ask_permission(command)
        if decision.get("behavior") == "allow":
            finish(sid, f"ran: {decision['updatedInput']['command']}")
        else:
            finish(sid, f"not allowed: {decision.get('message')}")
    elif scenario == "block":               # cursor/codex: skip what is not allowed
        argv = sys.argv[1:]
        forced = "--force" in argv or "--dangerously-bypass-approvals-and-sandbox" in argv
        if forced:
            finish(sid, "ran: touch probe.txt")
        else:
            if AGENT == "codex":
                out({"type": "item.completed", "item": {
                    "type": "command_execution", "command": "touch probe.txt",
                    "status": "declined", "exit_code": -1, "aggregated_output": "rejected"}})
            else:
                out({"type": "tool_call", "subtype": "completed", "session_id": sid,
                     "tool_call": {"shellToolCall": {"args": {"command": "touch probe.txt"},
                                   "result": {"rejected": {"command": "touch probe.txt"}}}}})
            finish(sid, "I could not run touch probe.txt")
    elif scenario == "noresult":
        say(sid, "partial thoughts")
        return 0
    elif scenario == "unicode":
        finish(sid, unicode_answer())
    elif scenario == "drip":
        steps = re.search(r"steps=(\d+)", prompt)
        for i in range(int(steps.group(1)) if steps else 24):
            tool(sid, f"/tmp/drip-{i:02d}.py")
            time.sleep(0.25)
        finish(sid, f"drip done: {first}")
    elif scenario == "gate":
        say(sid, "waiting at the gate")
        gate, deadline = os.environ.get("FAKE_AGENT_GATE", ""), time.monotonic() + 60
        while gate and not os.path.exists(gate) and time.monotonic() < deadline:
            time.sleep(0.05)
        finish(sid, f"gate passed: {first}")
    elif scenario == "iserror" and AGENT == "claude":
        # The Claude CLI's headless docs: on a rate limit `is_error` is true while `subtype`
        # stays "success"; the result text is the API error
        out({"type": "result", "subtype": "success", "is_error": True, "session_id": sid,
             "result": "API Error: Request rejected (429) · Rate limit reached. "
                       "Please try again later.",
             "usage": {"input_tokens": 0, "output_tokens": 0}})
    elif scenario == "sigterm":
        # SIGTERM mid-turn: the CLI exits 143 without a result event
        say(sid, "half of the answer")
        print("Received SIGTERM, shutting down", file=sys.stderr, flush=True)
        return 143
    elif scenario == "bgstill":
        finish(sid, f"main work done: {first}")
        print("Background tasks still running; exiting after the wait limit.",
              file=sys.stderr, flush=True)
        return 0
    else:
        finish(sid, f"unknown scenario {scenario}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
