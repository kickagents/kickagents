#!/usr/bin/env python3
"""Permission prompts from Claude Code, answered in Telegram.

Claude Code starts this as a stdio MCP server (`--mcp-config`) and calls its `approve` tool
whenever a tool call needs the owner's permission (`--permission-prompt-tool
mcp__kickagents__approve`). The tool forwards the request to the running bot over a local
Unix socket and blocks until the owner taps Allow or Deny in the chat (or the request times
out, which denies it). Standard library only; no network.

Environment (set by the bot for each run):
  KICKAGENTS_APPROVAL_SOCKET   the bot's Unix socket (tcp:127.0.0.1:<port> on Windows)
  KICKAGENTS_APPROVAL_KEY      random key that identifies the run (and so the chat)
"""

import json
import os
import sys

# started by file path (sys.executable + this file): make the `agentbot` package importable.
# Only when missing: in a pip install that folder is site-packages, already on the path
# after the standard library, which it must not shadow.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from agentbot import oscompat  # noqa: E402 - after the path set-up above

PROTOCOL_FALLBACK = "2025-06-18"
NO_ANSWER = "kickagents gave no answer (the bot is busy or restarting): not allowed this time."
TOOL = {
    "name": "approve",
    "description": "Ask the bot owner in Telegram whether a tool call may run.",
    "inputSchema": {
        "type": "object",
        "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                       "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"],
    },
}


def ask_bot(tool_name, tool_input):
    """The owner's decision as Claude's permission result dict."""
    path = os.environ.get("KICKAGENTS_APPROVAL_SOCKET", "")
    key = os.environ.get("KICKAGENTS_APPROVAL_KEY", "")
    if not path or not key:
        return {"behavior": "deny", "message": "kickagents approvals are not available"}
    try:
        with oscompat.connect(path) as s:   # Unix socket, or 127.0.0.1 on Windows
            req = {"key": key, "tool_name": tool_name, "input": tool_input}
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():                 # closed without a decision: not the owner's "no"
            return {"behavior": "deny", "message": NO_ANSWER}
        answer = json.loads(buf.decode("utf-8"))
        if not isinstance(answer, dict):  # `[]`, `null`, `"yes"`: no decision
            raise ValueError("the reply is not a JSON object")
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
        # closed without a decision (reset, broken pipe); a refused connect keeps its reason
        return {"behavior": "deny", "message": NO_ANSWER}
    except (OSError, ValueError) as e:
        return {"behavior": "deny", "message": f"kickagents could not ask the owner: {e}"}
    if answer.get("allow"):
        return {"behavior": "allow", "updatedInput": tool_input}
    return {"behavior": "deny", "message": answer.get("message") or "The owner denied this."}


def handle(msg):
    """One JSON-RPC message -> response dict, or None for notifications."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_FALLBACK
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "kickagents", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        args = params.get("arguments") or {}
        if params.get("name") != "approve":
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": "unknown tool"}}
        decision = ask_bot(str(args.get("tool_name") or ""), args.get("input") or {})
        result = {"content": [{"type": "text", "text": json.dumps(decision)}]}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        out = handle(msg) if isinstance(msg, dict) else None
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
