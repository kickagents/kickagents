"""Approve or deny an agent's tool call from Telegram.

Claude Code asks through `bin/approval_mcp.py` (its `--permission-prompt-tool`), which
connects to the broker's Unix socket with the run's random key. The broker sends the owner
a card ("🔐 Claude wants to run: ...") with Allow / Deny / Always buttons, marks the progress
card as waiting, reminds once, and denies on timeout. "Always" stores a rule for this chat
and project for the bot's lifetime (e.g. `Bash: git push`), so the same kind of call passes
without asking again.

The socket lives in a private 0700 temp directory and every request must carry the key of a
live run, so other users on the machine and finished runs cannot inject decisions.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import time

BROKER = None                     # the app's broker (set by App.run); None in unit tests
REMIND_AFTER_SEC = 120
PREVIEW_CHARS = 700


def rule_for(tool, tool_input):
    """The 'always allow' rule a decision applies to: the command's program and subcommand
    for shell tools (`Bash: git push`), the tool name for everything else."""
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(cmd, str) and cmd.strip():
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        head = [w for w in words[:2] if w and w[0] not in "-|&;<>$(\"'" and "=" not in w]
        if len(head) == 2 and not head[1].replace("-", "").replace("_", "").isalnum():
            head = head[:1]
        return f"{tool}: {' '.join(head) or cmd.split()[0]}"
    return tool


def preview(tool, tool_input):
    """Short, readable description of the call. Long commands keep head and tail."""
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "url", "query", "pattern"):
            v = tool_input.get(key)
            if isinstance(v, str) and v.strip():
                text = v.strip()
                break
        else:
            text = json.dumps(tool_input, ensure_ascii=False)
    else:
        text = str(tool_input)
    if len(text) > PREVIEW_CHARS:
        half = PREVIEW_CHARS // 2
        text = text[:half] + " … " + text[-half:]
    return text


class Request:
    def __init__(self, rid, run, tool, tool_input):
        self.id, self.run, self.tool, self.input = rid, run, tool, tool_input
        self.rule = rule_for(tool, tool_input)
        self.done = threading.Event()
        self.allow = False
        self.reason = ""
        self.message_id = None


class Run:
    def __init__(self, key, chat_id, cwd, agent, card):
        self.key, self.chat_id, self.cwd, self.agent, self.card = key, chat_id, cwd, agent, card


class ApprovalBroker:
    def __init__(self, tg, timeout_sec=600, remind_sec=REMIND_AFTER_SEC):
        self.tg = tg
        self.timeout_sec = timeout_sec
        self.remind_sec = remind_sec
        self.lock = threading.Lock()
        self.runs = {}                # key -> Run
        self.requests = {}            # id -> Request (pending only)
        self.rules = {}               # (chat_id, cwd) -> set of rules
        self.counter = 0
        self.dir = tempfile.mkdtemp(prefix="kickagents-")
        os.chmod(self.dir, 0o700)
        self.path = os.path.join(self.dir, "approve.sock")
        self.sock = None

    # -- lifecycle --
    def start(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        os.chmod(self.path, 0o600)
        self.sock.listen(16)
        threading.Thread(target=self._accept, daemon=True, name="approvals").start()
        return self

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    # -- runs --
    def register(self, chat_id, cwd, agent, card=None):
        key = secrets.token_hex(16)
        with self.lock:
            self.runs[key] = Run(key, chat_id, os.path.realpath(cwd or "."), agent, card)
        return key

    def unregister(self, key):
        with self.lock:
            run = self.runs.pop(key, None)
            pending = [r for r in self.requests.values() if r.run is run]
        for req in pending:
            self._resolve(req, False, "The task ended.", "⏹ The task ended before an answer.")

    def env(self, key):
        return {"KICKAGENTS_APPROVAL_SOCKET": self.path, "KICKAGENTS_APPROVAL_KEY": key}

    def claude_argv(self, key):
        """Extra `claude` arguments that route permission prompts to this broker."""
        server = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "bin", "approval_mcp.py")
        config = {"mcpServers": {"kickagents": {"command": sys.executable, "args": [server],
                                                "env": self.env(key)}}}
        return ["--mcp-config", json.dumps(config),
                "--permission-prompt-tool", "mcp__kickagents__approve"]

    def pending_for(self, chat_id):
        with self.lock:
            return [r for r in self.requests.values() if r.run.chat_id == chat_id]

    # -- socket side --
    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            try:
                buf = b""
                while not buf.endswith(b"\n") and len(buf) < 1_000_000:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                msg = json.loads(buf.decode("utf-8") or "{}")
                allow, reason = self.ask(msg.get("key", ""), str(msg.get("tool_name") or ""),
                                         msg.get("input") or {})
                conn.sendall((json.dumps({"allow": allow, "message": reason}) + "\n").encode())
            except (OSError, ValueError) as e:
                print(f"[warn] approvals: {e}", file=sys.stderr)

    # -- the decision --
    def ask(self, key, tool, tool_input):
        """Block until the owner decides. Returns (allow, reason for a denial)."""
        with self.lock:
            run = self.runs.get(key)
            if run is None:
                return False, "This request does not belong to a running task."
            rules = self.rules.get((run.chat_id, run.cwd), set())
            req = Request(None, run, tool, tool_input)
            if req.rule in rules:
                return True, ""
            self.counter += 1
            req.id = str(self.counter)
            self.requests[req.id] = req
        self._send_card(req)
        self._set_waiting(run, True)
        reminded = False
        deadline = time.monotonic() + self.timeout_sec
        while not req.done.wait(1.0):
            now = time.monotonic()
            if not reminded and now >= deadline - self.timeout_sec + self.remind_sec:
                reminded = True
                self.tg.send(run.chat_id, f"🔔 {run.agent} is waiting for your decision above.")
            if now >= deadline:
                mins = max(1, self.timeout_sec // 60)
                self._resolve(req, False, "No answer from the owner in time.",
                              f"⌛ No answer in {mins} min: denied.")
                break
        self._set_waiting(run, bool(self.pending_for(run.chat_id)))
        return req.allow, req.reason

    def _send_card(self, req):
        run = req.run
        text = (f"🔐 {run.agent} wants to use {req.tool}:\n\n{preview(req.tool, req.input)}\n\n"
                f"📁 {os.path.basename(run.cwd) or run.cwd}")
        rows = [[{"text": "✅ Allow", "callback_data": f"ap:{req.id}:y"},
                 {"text": "❌ Deny", "callback_data": f"ap:{req.id}:n"}],
                [{"text": f"✅ Always allow {req.rule}"[:60], "callback_data": f"ap:{req.id}:a"}]]
        markup = {"inline_keyboard": rows}
        send_card = getattr(self.tg, "send_card", None)
        if send_card is not None:
            try:                                  # a question: this one notifies
                req.message_id = send_card(run.chat_id, text, markup, silent=False)
            except TypeError:
                req.message_id = send_card(run.chat_id, text, markup)
        else:
            self.tg.send_markup(run.chat_id, text, markup)

    def _set_waiting(self, run, waiting):
        card = run.card
        if card is not None:
            card.waiting = "waiting for your approval" if waiting else ""
            try:
                card.update(force=True)
            except Exception as e:  # noqa: BLE001 - a card glitch must not block a decision
                print(f"[warn] approvals card: {e}", file=sys.stderr)

    def _resolve(self, req, allow, reason, card_text):
        with self.lock:
            if req.done.is_set():
                return False
            self.requests.pop(req.id, None)
            req.allow, req.reason = allow, reason
            req.done.set()
        if req.message_id:
            text = (f"{card_text}\n\n{req.run.agent} · {req.tool}:\n"
                    f"{preview(req.tool, req.input)}")
            self.tg.edit_message(req.run.chat_id, req.message_id, text, None)
        return True

    def on_callback(self, cbq, chat_id, data):
        """`ap:<id>:y|n|a` from the owner. Answers the callback query."""
        cbq_id = cbq.get("id")
        try:
            _, rid, choice = data.split(":", 2)
        except ValueError:
            self.tg.answer_cbq(cbq_id)
            return
        with self.lock:
            req = self.requests.get(rid)
        if req is None or req.run.chat_id != chat_id:
            self.tg.answer_cbq(cbq_id, "This request has already been answered")
            msg = cbq.get("message") or {}
            if req is None and msg.get("message_id"):
                self.tg.edit_message(chat_id, msg["message_id"],
                                     (msg.get("text") or "🔐 Request") + "\n\n(already answered)",
                                     None)
            return
        if choice == "a":
            with self.lock:
                self.rules.setdefault((chat_id, req.run.cwd), set()).add(req.rule)
            done = self._resolve(req, True, "", f"✅ Allowed, and from now on: {req.rule}")
            self.tg.answer_cbq(cbq_id, "Always allowed" if done else None)
        elif choice == "y":
            done = self._resolve(req, True, "", "✅ Allowed")
            self.tg.answer_cbq(cbq_id, "Allowed" if done else None)
        else:
            done = self._resolve(req, False, "The owner denied this.", "❌ Denied")
            self.tg.answer_cbq(cbq_id, "Denied" if done else None)

    def forget_rules(self, chat_id):
        with self.lock:
            for k in [k for k in self.rules if k[0] == chat_id]:
                del self.rules[k]
