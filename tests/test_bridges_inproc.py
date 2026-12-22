"""The Cursor (ACP) and Codex (app-server) bridges driven in-process.

tests/test_acp_bridge.py and tests/test_codex_bridge.py run the bridges as programs against
the fake agent. These tests drive `Bridge` directly with a scripted fake agent process, so
the error paths (failed handshakes, an agent that exits mid-turn, a stuck agent on stop,
garbage on the wire) and the mapping of permission requests to answers are checked one by
one. Nothing here starts a process or opens a socket: `ask_bot` is replaced per test.
"""

import argparse
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentbot import oscompat
from agentbot.helpers import acp_bridge, codex_bridge

DEADLINE = 10


class FakeStdin:
    def __init__(self, proc):
        self.proc, self.closed = proc, False

    def write(self, data):
        if self.closed or self.proc.broken:
            raise (ValueError("closed") if self.closed else BrokenPipeError())
        for line in data.splitlines():
            msg = json.loads(line)
            self.proc.written.append(msg)
            self.proc.on_message(msg)

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self.proc.eof()


class FakeProc:
    """An agent process speaking JSON-RPC lines. `script` maps a method to its reply: a dict
    `result`, an `{"error": ...}` dict, or a callable (proc, msg) -> either. `after` maps a
    method to messages pushed once the reply is out (notifications, requests, or "EOF")."""

    def __init__(self, script=None, after=None, hang=0):
        self.script, self.after = dict(script or {}), dict(after or {})
        self.q = queue.Queue()
        self.written, self.broken, self.returncode = [], False, None
        self.hang = hang                  # wait() timeouts before it "exits"
        self.signals = []
        self.stdin = FakeStdin(self)
        self.stdout = iter(self.q.get, None)

    def push(self, obj):
        if obj == "EOF":
            self.eof()
        else:
            self.q.put(obj if isinstance(obj, str) else json.dumps(obj) + "\n")

    def eof(self):
        self.returncode = 0 if self.returncode is None else self.returncode
        self.q.put(None)

    def on_message(self, msg):
        method = msg.get("method")
        if "id" not in msg or method is None:
            return                                     # a notification or our answer
        reply = self.script.get(method, {})
        if callable(reply):
            reply = reply(self, msg)
        if reply is not None:
            body = reply if "error" in reply else {"result": reply}
            self.push(dict({"jsonrpc": "2.0", "id": msg["id"]}, **body))
        for m in self.after.get(method, []):
            self.push(m)

    def sent(self, method):
        return [m for m in self.written if m.get("method") == method]

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.hang:
            self.hang -= 1
            raise subprocess.TimeoutExpired("agent", timeout)
        return self.returncode

    def terminate(self):
        self.signals.append("terminate")

    def kill(self):
        self.signals.append("kill")


def note(method, **params):
    return {"jsonrpc": "2.0", "method": method, "params": params}


class BridgeCase:
    """Tests both bridges share (a mixin: run through the subclasses only)."""

    mod = None

    def setUp(self):
        self.err = io.StringIO()
        patches = [mock.patch.object(sys, "stderr", self.err),
                   mock.patch.object(oscompat, "resolve_argv", side_effect=list)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.asked = []
        self.answer = (True, "")

    def fake_ask(self, path, key, tool, tool_input):
        self.asked.append((tool, tool_input))
        return self.answer

    def args(self, **kw):
        base = {"cwd": "", "prompt": "hi", "resume": "", "model": "", "effort": "",
                "restore_file": "", "auto_allow": False, "approval_socket": "s",
                "approval_key": "k"}
        base.update(kw)
        return argparse.Namespace(**base)

    def bridge(self, **kw):
        out = io.StringIO()
        b = self.mod.Bridge(self.args(**kw), ["agent"], out=out)
        b.out_buf = out
        return b

    def events(self, b):
        return [json.loads(x) for x in b.out_buf.getvalue().splitlines()]

    def run_with(self, b, proc):
        """b.run() against `proc`, with a deadline instead of a hang."""
        box = {}
        with mock.patch.object(self.mod.subprocess, "Popen", return_value=proc), \
                mock.patch.object(self.mod, "ask_bot", side_effect=self.fake_ask):
            t = threading.Thread(target=lambda: box.setdefault("rc", b.run()), daemon=True)
            t.start()
            t.join(DEADLINE)
        self.assertFalse(t.is_alive(), "the bridge did not finish")
        return box["rc"]

    def attached(self, b):
        """b with a fake process, for calling its handlers directly."""
        b.proc = FakeProc()
        return b.proc

    # -- shared by both bridges --
    def test_reader_skips_noise_and_marks_the_end(self):
        b = self.bridge()
        proc = self.attached(b)
        for line in ("\n", "   \n", "not json\n", "[1, 2]\n", "7\n"):
            proc.push(line)
        proc.push({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
        proc.eof()
        b.reader()
        self.assertTrue(b.closed)
        self.assertEqual(b.responses, {1: {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}})
        self.assertEqual(self.events(b), [])

    def test_a_request_after_the_agent_exited_gets_an_error(self):
        b = self.bridge()
        self.attached(b)
        b.closed = True
        self.assertIn("error", b.request("anything", {}))

    def test_writing_to_a_dead_agent_does_not_raise(self):
        b = self.bridge()
        proc = self.attached(b)
        proc.broken = True
        b._write({"x": 1})
        proc.broken = False
        proc.stdin.closed = True
        b._write({"x": 2})
        self.assertEqual(proc.written, [])

    def test_unknown_requests_from_the_agent_get_method_not_found(self):
        b = self.bridge()
        proc = self.attached(b)
        b.on_request({"id": 9, "method": "fs/read_text_file", "params": {}})
        self.assertEqual(proc.written[-1]["id"], 9)
        self.assertEqual(proc.written[-1]["error"]["code"], -32601)

    def test_stop_escalates_for_a_stuck_agent(self):
        for hang, signals in ((0, []), (1, ["terminate"]), (2, ["terminate", "kill"])):
            b = self.bridge()
            proc = self.attached(b)
            proc.hang = hang
            b.stop()
            self.assertTrue(proc.stdin.closed)
            self.assertEqual(proc.signals, signals)

    def test_stop_without_a_process_and_with_a_closed_pipe(self):
        b = self.bridge()
        b.stop()                                      # never started: nothing to do
        proc = self.attached(b)
        with mock.patch.object(proc.stdin, "close", side_effect=OSError("gone")):
            b.stop()
        self.assertEqual(proc.signals, [])

    def test_parse_defaults_and_prompt_sources(self):
        args, agent = self.mod.parse(["--cwd", "/w", "--prompt", "x"])
        self.assertEqual(agent, self.default_agent)
        self.assertEqual(args.prompt, "x")
        _, agent = self.mod.parse(["--prompt", "x", "--"])
        self.assertEqual(agent, self.default_agent)               # empty after "--"
        _, agent = self.mod.parse(["--", "my-agent", "--flag"])
        self.assertEqual(agent, ["my-agent", "--flag"])
        with mock.patch.dict(os.environ, {"KICKAGENTS_PROMPT": "from env"}):
            self.assertEqual(self.mod.parse([])[0].prompt, "from env")
        stdin = mock.Mock(buffer=io.BytesIO("ünïcode & %PATH%".encode()))
        with mock.patch.object(sys, "stdin", stdin):
            self.assertEqual(self.mod.parse(["--prompt-stdin"])[0].prompt, "ünïcode & %PATH%")
        self.assertEqual(self.mod.read_stdin_prompt(io.BytesIO(b"\xff ok")), "� ok")


class CodexBridgeTests(BridgeCase, unittest.TestCase):
    mod = codex_bridge
    default_agent = ["codex", "app-server"]

    def proc(self, turn_status="completed", **over):
        script = {"initialize": {"userAgent": "codex"},
                  "thread/start": {"thread": {"id": "th-1"}, "model": "gpt-x"},
                  "turn/start": {"turn": {"id": "tu-1"}}}
        script.update(over.pop("script", {}))
        after = {"turn/start": [note("turn/completed", turn={"id": "tu-1", "status": turn_status})]}
        after.update(over.pop("after", {}))
        return FakeProc(script, after, **over)

    def test_handshake_failures_end_the_turn_with_the_reason(self):
        cases = (("initialize", {"error": {"message": "boom"}}, "Codex initialize failed: boom"),
                 ("thread/start", {"error": {"message": "401 Unauthorized"}}, codex_bridge.NOT_LOGGED_IN),
                 ("thread/start", {"error": {"message": "disk full"}}, "Codex thread/start failed: disk full"),
                 ("turn/start", {"error": {"message": "not logged in"}}, codex_bridge.NOT_LOGGED_IN),
                 ("turn/start", {"error": {}}, "Codex turn/start failed: error"))
        for method, reply, text in cases:
            with self.subTest(method=method, text=text):
                b = self.bridge()
                self.assertEqual(self.run_with(b, self.proc(script={method: reply})), 1)
                self.assertEqual(self.events(b)[-1], {"type": "turn.failed", "error": {"message": text}})

    def test_a_resume_that_needs_a_login_does_not_start_a_new_thread(self):
        b = self.bridge(resume="old")
        proc = self.proc(script={"thread/resume": {"error": {"message": "unauthorized"}}})
        self.assertEqual(self.run_with(b, proc), 1)
        self.assertEqual(proc.sent("thread/start"), [])
        self.assertEqual(self.events(b)[-1]["error"]["message"], codex_bridge.NOT_LOGGED_IN)

    def test_a_resumed_thread_reports_its_model_and_effort(self):
        b = self.bridge(resume="th-9")
        proc = self.proc(script={"thread/resume": {"thread": {"id": "th-9"}, "model": "gpt-y",
                                                   "reasoningEffort": "low"}})
        self.assertEqual(self.run_with(b, proc), 0)
        ev = self.events(b)
        self.assertEqual(ev[0], {"type": "thread.started", "thread_id": "th-9"})
        self.assertEqual(ev[1], {"type": "turn_context", "payload": {"model": "gpt-y", "effort": "low"}})
        self.assertTrue(proc.sent("thread/resume")[0]["params"]["excludeTurns"])
        self.assertEqual(proc.sent("thread/start"), [])

    def test_a_failed_turn_says_why(self):
        for turn, notes, text in (
                ({"status": "failed", "error": {"codexErrorInfo": "unauthorized"}}, [], codex_bridge.NOT_LOGGED_IN),
                ({"status": "failed", "error": {"message": "context too long"}}, [], "context too long"),
                ({"status": "interrupted"}, [], "turn interrupted"),
                ({"status": "failed"}, [note("error", error={"message": "rate limited"}, willRetry=False)],
                 "rate limited"),
                ({"status": "failed"}, [note("error", error={"codexErrorInfo": "unauthorized"})],
                 codex_bridge.NOT_LOGGED_IN)):
            with self.subTest(text=text):
                b = self.bridge()
                done = note("turn/completed", turn=dict(turn, id="tu-1"))
                self.assertEqual(self.run_with(b, self.proc(after={"turn/start": notes + [done]})), 1)
                self.assertEqual(self.events(b)[-1]["error"]["message"], text)

    def test_a_retried_error_is_not_the_reason(self):
        b = self.bridge()
        notes = [note("error", error={"message": "reconnecting"}, willRetry=True),
                 note("turn/completed", turn={"id": "tu-1", "status": "failed"})]
        self.run_with(b, self.proc(after={"turn/start": notes}))
        self.assertEqual(self.events(b)[-1]["error"]["message"], "turn failed")

    def test_an_agent_that_exits_mid_turn_fails_the_turn(self):
        b = self.bridge()
        self.assertEqual(self.run_with(b, self.proc(after={"turn/start": ["EOF"]})), 1)
        self.assertEqual(self.events(b)[-1]["error"]["message"], "codex exited before the turn finished")
        b = self.bridge()
        err = note("error", error={"message": "stream disconnected"})
        self.assertEqual(self.run_with(b, self.proc(after={"turn/start": [err, "EOF"]})), 1)
        self.assertEqual(self.events(b)[-1]["error"]["message"], "stream disconnected")

    def test_an_agent_that_exits_during_the_handshake(self):
        b = self.bridge()
        proc = self.proc(script={"initialize": lambda p, m: p.eof()})
        self.assertEqual(self.run_with(b, proc), 1)
        self.assertEqual(self.events(b)[-1]["error"]["message"], "Codex initialize failed: codex exited")

    def test_another_turns_completion_before_ours_is_ignored(self):
        b = self.bridge()
        early = note("turn/completed", turn={"id": "old-turn", "status": "failed"})

        def start(proc, msg):
            proc.push(early)                     # arrives before the turn/start reply
            return {"turn": {"id": "tu-1"}}
        self.assertEqual(self.run_with(b, self.proc(script={"turn/start": start})), 0)
        self.assertEqual(self.events(b)[-1]["type"], "turn.completed")

    def test_items_of_another_turn_are_not_shown(self):
        b = self.bridge()
        b.turn = "tu-1"
        item = {"id": "i1", "type": "agentMessage", "text": "from elsewhere"}
        b.on_notification("item/completed", {"turnId": "other", "item": item})
        self.assertEqual(self.events(b), [])
        b.on_notification("item/completed", {"turnId": "tu-1", "item": item})
        b.on_notification("item/completed", {"item": dict(item, id="i2")})     # no turn id: ours
        self.assertEqual(len(self.events(b)), 2)

    def test_item_shapes(self):
        b = self.bridge()
        b.denied.add("f2")
        for item in ({"id": "a0", "type": "agentMessage", "text": "  "},
                     {"id": "m1", "type": "mcpToolCall", "server": "s", "tool": "t", "status": "failed"},
                     {"id": "m2", "type": "mcpToolCall", "server": "s", "tool": "t", "status": "weird"},
                     {"id": "f1", "type": "fileChange", "status": "inProgress",
                      "changes": [{"path": "a.py", "kind": {"type": "update"}}, "junk",
                                  {"path": "b.py", "kind": "add"}]},
                     {"id": "f2", "type": "fileChange", "status": "completed", "changes": []},
                     {"id": "x", "type": "webSearch"}):
            b.on_item(item)
        ev = [e["item"] for e in self.events(b)]
        self.assertEqual([e["id"] for e in ev], ["m1", "m2", "f1", "f2"])
        self.assertEqual((ev[0]["status"], ev[1]["status"]), ("failed", ""))
        self.assertEqual(ev[2]["changes"], [{"path": "a.py", "kind": "update"}, {"path": "b.py", "kind": "add"}])
        self.assertEqual(ev[2]["status"], "in_progress")
        self.assertEqual(ev[3]["status"], "denied")

    def test_token_usage_without_a_context_window(self):
        b = self.bridge()
        b.on_notification("thread/tokenUsage/updated", {"tokenUsage": {"total": {"inputTokens": 3}, "last": None}})
        info = self.events(b)[0]["payload"]["info"]
        self.assertEqual(info, {"total_token_usage": {"input_tokens": 3}, "last_token_usage": {}})
        self.assertEqual(codex_bridge.snake("x"), {})
        self.assertEqual(codex_bridge.snake({"newField": 1}), {"newField": 1})

    def approve(self, method, params, answer=(True, ""), **kw):
        b = self.bridge(**kw)
        proc = self.attached(b)
        self.answer = answer
        self.asked = []
        with mock.patch.object(codex_bridge, "ask_bot", side_effect=self.fake_ask):
            b.on_request({"id": "r1", "method": method, "params": params})
        (reply,) = proc.written
        self.assertEqual(reply["id"], "r1")
        return b, reply["result"]

    def test_command_and_file_approvals_map_to_accept_or_decline(self):
        _, r = self.approve("item/commandExecution/requestApproval", {"itemId": "c1", "command": "rm -rf build"})
        self.assertEqual(r, {"decision": "accept"})
        self.assertEqual(self.asked, [("Bash", {"command": "rm -rf build"})])
        b, r = self.approve("item/commandExecution/requestApproval", {"itemId": "c1"}, answer=(False, "no"))
        self.assertEqual(r, {"decision": "decline"})
        self.assertEqual(self.asked, [("Bash", {"command": "command"})])
        self.assertEqual(b.denied, {"c1"})
        self.assertIn("[codex] denied: no", self.err.getvalue())

    def test_file_approval_names_the_files_or_the_root(self):
        b = self.bridge()
        proc = self.attached(b)
        b.on_notification("item/started", {"item": {"id": "f1", "type": "fileChange",
                                                    "changes": [{"path": "a.py"}, {"path": ""}, {"path": "b.py"}]}})
        with mock.patch.object(codex_bridge, "ask_bot", side_effect=self.fake_ask):
            b.on_request({"id": 1, "method": "item/fileChange/requestApproval", "params": {"itemId": "f1"}})
            b.on_request({"id": 2, "method": "item/fileChange/requestApproval",
                          "params": {"itemId": "zz", "grantRoot": "/repo"}})
            b.on_request({"id": 3, "method": "item/fileChange/requestApproval", "params": {}})
        self.assertEqual([a[1]["file_path"] for a in self.asked], ["a.py, b.py", "/repo", "files"])
        self.assertEqual([m["result"]["decision"] for m in proc.written], ["accept"] * 3)

    def test_permission_requests_grant_exactly_what_was_asked_or_nothing(self):
        wanted = {"network": {"enabled": True}}
        _, r = self.approve("item/permissions/requestApproval", {"itemId": "p", "permissions": wanted,
                                                                  "reason": "needs pip"})
        self.assertEqual(r, {"permissions": wanted})
        self.assertEqual(self.asked, [("Permissions", {"description": "needs pip"})])
        _, r = self.approve("item/permissions/requestApproval", {"permissions": wanted}, answer=(False, ""))
        self.assertEqual(r, {"permissions": {}})
        self.assertEqual(self.asked[0][1]["description"], "more access than the sandbox allows")

    def test_older_protocol_approvals(self):
        _, r = self.approve("execCommandApproval", {"callId": "c", "command": ["git", "push"]})
        self.assertEqual((r, self.asked), ({"decision": "approved"}, [("Bash", {"command": "git push"})]))
        _, r = self.approve("execCommandApproval", {"command": "ls"}, answer=(False, ""))
        self.assertEqual(r, {"decision": "denied"})
        _, r = self.approve("applyPatchApproval", {"fileChanges": {"b.py": {}, "a.py": {}}})
        self.assertEqual((r, self.asked), ({"decision": "approved"}, [("Edit", {"file_path": "a.py, b.py"})]))
        _, r = self.approve("applyPatchApproval", {}, answer=(False, ""))
        self.assertEqual((r, self.asked[0][1]), ({"decision": "denied"}, {"file_path": "files"}))

    def test_auto_allow_never_asks(self):
        _, r = self.approve("item/commandExecution/requestApproval", {"command": "x"},
                            answer=(False, ""), auto_allow=True)
        self.assertEqual((r, self.asked), ({"decision": "accept"}, []))

    def test_auth_detection_reads_whole_words(self):
        self.assertTrue(codex_bridge.is_auth({"error": {"message": "please log in"}}))
        self.assertFalse(codex_bridge.is_auth({"error": {"message": "thread codex-sess-14012 not found"}}))
        self.assertFalse(codex_bridge.is_auth({}))


class AcpBridgeTests(BridgeCase, unittest.TestCase):
    mod = acp_bridge
    default_agent = ["cursor-agent", "acp"]

    def proc(self, **over):
        script = {"initialize": {"protocolVersion": 1},
                  "session/new": {"sessionId": "s-1", "models": {"currentModelId": "default[]",
                                                                 "availableModels": []}},
                  "session/prompt": {"stopReason": "end_turn"}}
        script.update(over.pop("script", {}))
        return FakeProc(script, over.pop("after", {}), **over)

    def test_handshake_failures_end_with_the_reason_and_no_result(self):
        cases = (("initialize", {"error": {"message": "bad", "data": "protocol 2 only"}},
                  "Cursor initialize failed: bad: protocol 2 only"),
                 ("session/new", {"error": {"code": -32000, "message": "x"}}, acp_bridge.NOT_LOGGED_IN),
                 ("session/new", {"error": {"message": "no cwd", "data": {"details": "missing"}}},
                  "Cursor session/new failed: no cwd: missing"),
                 ("session/prompt", {"error": {"message": "Please log in"}}, acp_bridge.NOT_LOGGED_IN),
                 ("session/prompt", {"error": {"message": "overloaded"}}, "Cursor session/prompt failed: overloaded"))
        for method, reply, text in cases:
            with self.subTest(method=method, text=text):
                self.err.truncate(0)
                b = self.bridge()
                self.assertEqual(self.run_with(b, self.proc(script={method: reply})), 1)
                self.assertIn(text, self.err.getvalue())
                self.assertFalse([e for e in self.events(b) if e["type"] == "result"])

    def test_a_load_that_needs_a_login_does_not_start_a_new_session(self):
        b = self.bridge(resume="old")
        proc = self.proc(script={"session/load": {"error": {"message": "unauthorized"}}})
        self.assertEqual(self.run_with(b, proc), 1)
        self.assertEqual(proc.sent("session/new"), [])
        self.assertIn(acp_bridge.NOT_LOGGED_IN, self.err.getvalue())

    def test_words_before_a_prompt_error_are_still_shown(self):
        b = self.bridge()
        chunk = note("session/update", update={"sessionUpdate": "agent_message_chunk",
                                               "content": {"text": "partial"}})

        def prompt(proc, msg):
            proc.push(chunk)
            return {"error": {"message": "cut"}}
        self.assertEqual(self.run_with(b, self.proc(script={"session/prompt": prompt})), 1)
        self.assertEqual(self.events(b)[-1]["message"]["content"][0]["text"], "partial")

    def test_a_failed_model_switch_is_noticed_and_the_restore_file_cleared(self):
        d = self.tmpdir()
        restore = os.path.join(d, "restore.json")
        b = self.bridge(model="gpt-5", restore_file=restore)
        proc = self.proc(script={
            "session/new": {"sessionId": "s", "models": {"currentModelId": "default[]",
                                                         "availableModels": [{"modelId": "gpt-5"}]}},
            "session/set_model": {"error": {"message": "plan limit"}}})
        self.assertEqual(self.run_with(b, proc), 0)
        texts = [e["message"]["content"][0]["text"] for e in self.events(b) if e["type"] == "assistant"]
        self.assertTrue(any("did not switch to gpt-5" in t and "plan limit" in t for t in texts), texts)
        self.assertFalse(os.path.exists(restore))
        self.assertEqual(len(proc.sent("session/set_model")), 1)     # nothing to put back

    def tmpdir(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        return t.name

    def test_no_restore_when_the_agent_already_exited(self):
        b = self.bridge()
        proc = self.attached(b)
        b.session, b.restore_to = "s", "default[]"
        proc.returncode = 1
        b.restore_default()
        self.assertEqual(proc.written, [])
        self.assertEqual(b.restore_to, "")

    def permission(self, options, answer=(True, ""), call=None, **kw):
        b = self.bridge(**kw)
        self.answer, self.asked = answer, []
        with mock.patch.object(acp_bridge, "ask_bot", side_effect=self.fake_ask):
            out = b.on_permission({"toolCall": call or {"toolCallId": "t1", "kind": "execute",
                                                        "rawInput": {"command": "ls"}},
                                   "options": options})
        return b, out["outcome"]

    ALL = [{"optionId": "aa", "kind": "allow_always"}, {"optionId": "a1", "kind": "allow_once"},
           {"optionId": "ra", "kind": "reject_always"}, {"optionId": "r1", "kind": "reject_once"}]

    def test_allow_picks_once_before_always(self):
        _, out = self.permission(self.ALL)
        self.assertEqual(out, {"outcome": "selected", "optionId": "a1"})
        _, out = self.permission([o for o in self.ALL if o["optionId"] != "a1"])
        self.assertEqual(out, {"outcome": "selected", "optionId": "aa"})

    def test_deny_picks_reject_once_and_never_an_allow(self):
        b, out = self.permission(self.ALL, answer=(False, "The owner denied this."))
        self.assertEqual(out, {"outcome": "selected", "optionId": "r1"})
        self.assertEqual(b.denied, {"t1": "The owner denied this."})
        _, out = self.permission([o for o in self.ALL if o["optionId"] != "r1"], answer=(False, ""))
        self.assertEqual(out["optionId"], "ra")
        allow_only = [o for o in self.ALL if o["kind"].startswith("allow")]
        _, out = self.permission(allow_only, answer=(False, ""))
        self.assertEqual(out, {"outcome": "cancelled"})

    def test_allow_without_an_allow_option_cancels(self):
        _, out = self.permission([{"optionId": "r1", "kind": "reject_once"}])
        self.assertEqual(out, {"outcome": "cancelled"})
        _, out = self.permission([])
        self.assertEqual(out, {"outcome": "cancelled"})

    def test_auto_allow_does_not_ask(self):
        _, out = self.permission(self.ALL, answer=(False, ""), auto_allow=True)
        self.assertEqual((out["optionId"], self.asked), ("a1", []))

    def test_permission_request_is_answered_over_the_wire(self):
        b = self.bridge()
        proc = self.attached(b)
        with mock.patch.object(acp_bridge, "ask_bot", side_effect=self.fake_ask):
            b.on_request({"id": 4, "method": "session/request_permission",
                          "params": {"toolCall": {"toolCallId": "t"}, "options": self.ALL}})
        self.assertEqual(proc.written[-1], {"jsonrpc": "2.0", "id": 4, "result": {
            "outcome": {"outcome": "selected", "optionId": "a1"}}})

    def test_what_the_owner_is_asked_about(self):
        S = acp_bridge.permission_subject
        self.assertEqual(S({"kind": "execute", "title": "`make`"}, None), ("Bash", {"command": "make"}))
        self.assertEqual(S({"kind": "execute"}, ("shellToolCall", {"command": "known"})),
                         ("Bash", {"command": "known"}))
        self.assertEqual(S({"kind": "edit", "locations": [{"path": "/a.py"}]}, None),
                         ("Edit", {"file_path": "/a.py"}))
        self.assertEqual(S({"kind": "delete"}, ("deleteToolCall", {"path": "/b"})), ("Edit", {"file_path": "/b"}))
        self.assertEqual(S({"kind": "move", "title": "Move x"}, None), ("Edit", {"file_path": "Move x"}))
        self.assertEqual(S({"kind": "fetch", "title": "Fetch", "rawInput": {"url": "u"}}, None),
                         ("Fetch", {"url": "u"}))
        self.assertEqual(S({"title": "Thing"}, None), ("Thing", {"description": "Thing"}))
        self.assertEqual(S({}, None), ("tool", {"description": ""}))

    def test_tool_shapes(self):
        T = acp_bridge.tool_shape
        self.assertEqual(T({"kind": "search", "rawInput": {"pattern": "x", "path": "src"}}),
                         ("grepToolCall", {"path": "src", "pattern": "x"}))
        self.assertEqual(T({"kind": "read", "rawInput": {"filePath": "a"}}), ("readToolCall", {"path": "a"}))
        self.assertEqual(T({"kind": "read", "rawInput": {"path": ""}, "locations": ["x", {"path": "b"}]}),
                         ("readToolCall", {"path": "b"}))
        self.assertEqual(T({"kind": "switch_mode", "title": "Plan"}), ("switch_modeToolCall", {"description": "Plan"}))
        self.assertEqual(T({}), ("otherToolCall", {}))

    def update(self, b, **u):
        b.on_update(u)

    def test_tool_results_denied_failed_and_exit_codes(self):
        b = self.bridge()
        b.denied = {"d1": "The owner denied this.", "d2": "approvals are not available here", "d3": ""}
        for cid in ("d1", "d2", "d3", "f1", "e1", "e0"):
            self.update(b, sessionUpdate="tool_call", toolCallId=cid, kind="execute", rawInput={"command": cid})
        self.update(b, sessionUpdate="tool_call_update", toolCallId="unknown", status="completed")
        for cid in ("d1", "d2", "d3"):
            self.update(b, sessionUpdate="tool_call_update", toolCallId=cid, status="failed")
        self.update(b, sessionUpdate="tool_call_update", toolCallId="f1", status="failed",
                    content=[{"content": {"text": "no such"}}, {"content": {"text": "file"}}, "x", {}])
        self.update(b, sessionUpdate="tool_call_update", toolCallId="e1", status="completed",
                    rawOutput={"exitCode": 2, "stderr": "boom"})
        self.update(b, sessionUpdate="tool_call_update", toolCallId="e0", status="in_progress")
        done = {e["call_id"]: e["tool_call"]["shellToolCall"]["result"]
                for e in self.events(b) if e.get("subtype") == "completed"}
        self.assertEqual(done["d1"], {"error": "denied by the owner"})
        self.assertEqual(done["d2"], {"error": "not allowed: approvals are not available here"})
        self.assertEqual(done["d3"], {"error": "denied by the owner"})
        self.assertEqual(done["f1"], {"error": "no such file"})
        self.assertEqual(done["e1"], {"failure": {"exitCode": 2, "stdout": "", "stderr": "boom"}})
        self.assertNotIn("e0", done)
        self.assertEqual(b.denied, {})

    def test_a_tool_call_that_arrives_finished_is_completed_at_once(self):
        b = self.bridge()
        self.update(b, sessionUpdate="tool_call", toolCallId="t", kind="read", status="completed",
                    rawInput={"path": "a"}, rawOutput={"content": "x"})
        ev = self.events(b)
        self.assertEqual([e["subtype"] for e in ev], ["started", "completed"])
        self.assertEqual(ev[1]["tool_call"]["readToolCall"]["result"], {"success": {"content": "x"}})
        self.update(b, sessionUpdate="tool_call", toolCallId="u", kind="read", status="failed")
        self.assertEqual(self.events(b)[-1]["tool_call"]["readToolCall"]["result"], {"error": "failed"})

    def test_thinking_keeps_the_order_and_is_announced_once(self):
        b = self.bridge()
        self.update(b, sessionUpdate="agent_message_chunk", content={"text": "Hello "})
        self.update(b, sessionUpdate="agent_thought_chunk")
        self.update(b, sessionUpdate="agent_thought_chunk")
        self.update(b, sessionUpdate="agent_message_chunk", content={})
        self.update(b, sessionUpdate="agent_message_chunk", content={"text": "world"})
        self.update(b, sessionUpdate="agent_thought_chunk")
        self.assertEqual([e["type"] for e in self.events(b)], ["assistant", "thinking", "assistant", "thinking"])
        b.loading = True
        self.update(b, sessionUpdate="agent_message_chunk", content={"text": "replayed"})
        self.assertEqual(b.segment, [])

    def test_model_helpers(self):
        self.assertEqual(acp_bridge.model_key("cursor-gpt-5-high"), ("gpt", "5"))
        self.assertEqual(acp_bridge.match_model("Fancy", [{"modelId": "x[]", "name": "fancy"}, "junk"]), "x[]")
        self.assertEqual(acp_bridge.match_model("nope", [{"name": "nope"}]), "")
        self.assertEqual(acp_bridge.model_status("m[fast=maybe,effort=low,=x]"), {"model": "m", "effort": "low"})

    def test_restore_file_survives_garbage_and_write_errors(self):
        d = self.tmpdir()
        path = os.path.join(d, "r.json")
        for content in ("not json", "[1]", '{"model": null}'):
            with open(path, "w") as f:
                f.write(content)
            self.assertEqual(acp_bridge.read_restore(path), "")
        os.remove(path)
        acp_bridge.write_restore(os.path.join(d, "missing", "r.json"), "m")     # no folder: no raise
        acp_bridge.write_restore("", "m")
        acp_bridge.write_restore(path, "first")
        acp_bridge.write_restore(path, "second")                                 # the oldest stays
        self.assertEqual(acp_bridge.read_restore(path), "first")
        acp_bridge.clear_restore(path)
        acp_bridge.clear_restore(path)                                           # already gone
        acp_bridge.clear_restore("")
        self.assertFalse(os.path.exists(path))



if __name__ == "__main__":
    unittest.main()
