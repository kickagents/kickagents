"""The helpers' side of the approvals socket: what each helper makes of the bot's reply.

approval_mcp (Claude), acp_bridge (Cursor) and codex_bridge (Codex) each ask the bot over
the approvals socket. These tests drive their `ask_bot` with a fake socket, so every odd
reply (none, half, garbage, not an object, a reset) is checked without a real broker.
"""

import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentbot import oscompat
from agentbot.helpers import acp_bridge, approval_mcp, codex_bridge


class FakeSock:
    """A connected socket: records what is sent, hands out `chunks` (an exception in the list
    is raised instead), then b"" (closed)."""

    def __init__(self, chunks):
        self.chunks, self.sent, self.closed = list(chunks), b"", False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        if not self.chunks:
            return b""
        c = self.chunks.pop(0)
        if isinstance(c, BaseException):
            raise c
        return c


ENV = {"KICKAGENTS_APPROVAL_SOCKET": "/tmp/fake.sock", "KICKAGENTS_APPROVAL_KEY": "run-key"}


def mcp_ask(tool, tool_input):
    """approval_mcp.ask_bot in the (allow, note) shape of the bridges."""
    d = approval_mcp.ask_bot(tool, tool_input)
    if d["behavior"] == "allow":
        assert d["updatedInput"] == tool_input
        return True, ""
    return False, d["message"]


def bridge_ask(mod):
    return lambda tool, tool_input: mod.ask_bot("", "", tool, tool_input)


HELPERS = (("approval_mcp", approval_mcp, mcp_ask),
           ("acp_bridge", acp_bridge, bridge_ask(acp_bridge)),
           ("codex_bridge", codex_bridge, bridge_ask(codex_bridge)))


class AskBotTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

    def ask(self, ask, chunks=None, connect_error=None):
        sock = FakeSock(chunks or [])

        def connect(path):
            self.assertEqual(path, ENV["KICKAGENTS_APPROVAL_SOCKET"])
            if connect_error:
                raise connect_error
            return sock
        with mock.patch.object(oscompat, "connect", side_effect=connect):
            result = ask("Bash", {"command": "ls"})
        return result, sock

    def test_the_request_names_the_run_key_tool_and_input(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                _, sock = self.ask(ask, [b'{"allow": true}\n'])
                self.assertTrue(sock.sent.endswith(b"\n"))
                self.assertEqual(json.loads(sock.sent), {"key": "run-key", "tool_name": "Bash",
                                                         "input": {"command": "ls"}})
                self.assertTrue(sock.closed)

    def test_allow_and_deny(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                self.assertEqual(self.ask(ask, [b'{"allow": true}\n'])[0], (True, ""))
                self.assertEqual(self.ask(ask, [b'{"allow": false, "message": "not now"}\n'])[0],
                                 (False, "not now"))

    def test_a_reply_split_over_several_reads_is_joined(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                self.assertEqual(self.ask(ask, [b'{"al', b'low": ', b'true}\n'])[0], (True, ""))

    def test_a_reply_without_newline_before_close_still_counts(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                self.assertEqual(self.ask(ask, [b'{"allow": true}'])[0], (True, ""))

    def test_only_a_true_allow_allows(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                for reply in (b'{}\n', b'{"allow": 0}\n', b'{"allow": null}\n', b'{"allow": ""}\n'):
                    allowed, _ = self.ask(ask, [reply])[0]
                    self.assertFalse(allowed, reply)

    def test_closed_without_a_decision_is_no_answer_not_a_denial(self):
        for name, mod, ask in HELPERS:
            with self.subTest(helper=name):
                for chunks in ([], [b"\n"], [b"  \n"]):
                    self.assertEqual(self.ask(ask, chunks)[0], (False, mod.NO_ANSWER))

    def test_a_reset_is_no_answer(self):
        for name, mod, ask in HELPERS:
            with self.subTest(helper=name):
                for exc in (ConnectionResetError(), ConnectionAbortedError(), BrokenPipeError()):
                    self.assertEqual(self.ask(ask, [exc])[0], (False, mod.NO_ANSWER))
                    self.assertEqual(self.ask(ask, connect_error=exc)[0], (False, mod.NO_ANSWER))

    def test_no_bot_to_ask_is_a_denial_with_the_reason(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                for exc in (FileNotFoundError("no socket"), ConnectionRefusedError("refused"),
                            TimeoutError("timed out")):
                    allowed, note = self.ask(ask, connect_error=exc)[0]
                    self.assertFalse(allowed)
                    self.assertIn("could not ask the owner", note)
                allowed, note = self.ask(ask, [b'{"allow": true', TimeoutError("slow")])[0]
                self.assertFalse(allowed)
                self.assertIn("could not ask the owner", note)

    def test_garbage_replies_deny(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                for reply in (b"yes\n", b'{"allow": tru\n', b"\xff\xfe\n"):
                    allowed, note = self.ask(ask, [reply])[0]
                    self.assertFalse(allowed, reply)
                    self.assertIn("could not ask the owner", note)

    def test_a_reply_that_is_not_an_object_denies_instead_of_crashing(self):
        # json.loads accepts these; .get on them used to raise AttributeError and take the
        # helper down instead of denying
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                for reply in (b"[]\n", b"null\n", b'"allow"\n', b"true\n", b"1\n"):
                    allowed, note = self.ask(ask, [reply])[0]
                    self.assertFalse(allowed, reply)
                    self.assertIn("not a JSON object", note)

    def test_without_socket_or_key_nothing_is_asked(self):
        for name, _mod, ask in HELPERS:
            with self.subTest(helper=name):
                for env in ({"KICKAGENTS_APPROVAL_SOCKET": ""}, {"KICKAGENTS_APPROVAL_KEY": ""}):
                    with mock.patch.dict(os.environ, env), \
                            mock.patch.object(oscompat, "connect") as connect:
                        allowed, note = ask("Bash", {})
                    self.assertFalse(allowed)
                    self.assertIn("not available", note)
                    connect.assert_not_called()

    def test_mcp_denial_without_a_message_says_the_owner_denied(self):
        d, _ = self.ask(approval_mcp.ask_bot, [b'{"allow": false}\n'])
        self.assertEqual(d, {"behavior": "deny", "message": "The owner denied this."})

    def test_bridges_prefer_explicit_path_and_key_over_the_environment(self):
        for mod in (acp_bridge, codex_bridge):
            sock = FakeSock([b'{"allow": true}\n'])
            with mock.patch.object(oscompat, "connect", return_value=sock) as connect:
                self.assertEqual(mod.ask_bot("/other.sock", "k2", "Edit", {}), (True, ""))
            connect.assert_called_once_with("/other.sock")
            self.assertEqual(json.loads(sock.sent)["key"], "k2")


class McpProtocolTests(unittest.TestCase):
    def call(self, msg):
        return approval_mcp.handle(msg)

    def test_notifications_get_no_reply(self):
        self.assertIsNone(self.call({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.call({"method": "tools/call", "params": {"name": "approve"}}))

    def test_initialize_echoes_the_client_protocol_or_falls_back(self):
        r = self.call({"id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
        self.assertEqual(r["result"]["protocolVersion"], "2099-01-01")
        self.assertEqual(r["result"]["capabilities"], {"tools": {}})
        for params in (None, {}, {"protocolVersion": ""}):
            r = self.call({"id": 2, "method": "initialize", "params": params})
            self.assertEqual(r["result"]["protocolVersion"], approval_mcp.PROTOCOL_FALLBACK)

    def test_ping_and_unknown_methods(self):
        self.assertEqual(self.call({"id": 0, "method": "ping"}), {"jsonrpc": "2.0", "id": 0, "result": {}})
        r = self.call({"id": "x", "method": "resources/list"})
        self.assertEqual(r["error"]["code"], -32601)
        self.assertEqual(r["id"], "x")

    def test_only_the_approve_tool_can_be_called(self):
        with mock.patch.object(approval_mcp, "ask_bot") as ask:
            r = self.call({"id": 3, "method": "tools/call", "params": {"name": "Bash"}})
            self.assertEqual(r["error"]["code"], -32602)
            r = self.call({"id": 4, "method": "tools/call", "params": None})
            self.assertEqual(r["error"]["code"], -32602)
        ask.assert_not_called()

    def test_missing_arguments_are_asked_with_safe_defaults(self):
        decision = {"behavior": "deny", "message": "no"}
        with mock.patch.object(approval_mcp, "ask_bot", return_value=decision) as ask:
            r = self.call({"id": 5, "method": "tools/call", "params": {"name": "approve"}})
            ask.assert_called_once_with("", {})
            self.call({"id": 6, "method": "tools/call", "params": {
                "name": "approve", "arguments": {"tool_name": 7, "input": None}}})
            ask.assert_called_with("7", {})
        self.assertEqual(json.loads(r["result"]["content"][0]["text"]), decision)

    def test_main_skips_noise_and_answers_requests_in_order(self):
        lines = ["", "   ", "not json", "[1, 2]", "42",
                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                 json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("\n".join(lines) + "\n")), \
                mock.patch.object(sys, "stdout", out):
            approval_mcp.main()
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[1]["result"]["tools"], [approval_mcp.TOOL])


if __name__ == "__main__":
    unittest.main()
