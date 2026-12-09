"""Approve/Deny broker (agentbot/approvals.py) and the MCP server (bin/approval_mcp.py)."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import approvals  # noqa: E402

MCP = os.path.join(ROOT, "bin", "approval_mcp.py")


class FakeTG:
    def __init__(self):
        self.cards, self.edits, self.sent, self.cbq = [], [], [], []

    def send_card(self, chat_id, text, markup=None):
        self.cards.append((chat_id, text, markup))
        return len(self.cards)

    def edit_message(self, chat_id, message_id, text, markup=None):
        self.edits.append((message_id, text, markup))
        return True

    def send(self, chat_id, text):
        self.sent.append(text)

    def answer_cbq(self, cbq_id, text=None):
        self.cbq.append(text)


class RuleTests(unittest.TestCase):
    def test_rules_name_program_and_subcommand(self):
        self.assertEqual(approvals.rule_for("Bash", {"command": "git push origin main"}), "Bash: git push")
        self.assertEqual(approvals.rule_for("Bash", {"command": "rm -rf build"}), "Bash: rm")
        self.assertEqual(approvals.rule_for("Bash", {"command": "npm install left-pad"}), "Bash: npm install")
        self.assertEqual(approvals.rule_for("Bash", {"command": "FOO=1 make"}), "Bash: make")
        self.assertEqual(approvals.rule_for("WebFetch", {"url": "https://x"}), "WebFetch")

    def test_preview_keeps_head_and_tail_of_long_commands(self):
        cmd = "echo start " + "x" * 3000 + " end"
        text = approvals.preview("Bash", {"command": cmd})
        self.assertTrue(text.startswith("echo start"))
        self.assertTrue(text.endswith("end"))
        self.assertLessEqual(len(text), approvals.PREVIEW_CHARS + 5)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTG()
        self.broker = approvals.ApprovalBroker(self.tg, timeout_sec=5, remind_sec=60).start()
        self.key = self.broker.register(7, "/tmp", "Claude")

    def tearDown(self):
        self.broker.close()

    def ask_async(self, tool="Bash", tool_input=None, key=None):
        out = {}
        t = threading.Thread(target=lambda: out.update(
            r=self.broker.ask(key or self.key, tool, tool_input or {"command": "git push"})))
        t.start()
        return t, out

    def wait_card(self, n=1):
        deadline = time.monotonic() + 5
        while len(self.tg.cards) < n and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.tg.cards), n)
        return self.tg.cards[-1]

    def tap(self, data, chat_id=7):
        self.broker.on_callback({"id": "q", "message": {"message_id": 1}}, chat_id, data)

    def test_allow_and_deny(self):
        t, out = self.ask_async()
        _, text, markup = self.wait_card()
        self.assertIn("git push", text)
        data = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        self.assertEqual(data, ["ap:1:y", "ap:1:n", "ap:1:a"])
        self.tap("ap:1:y")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        t, out = self.ask_async()
        self.wait_card(2)
        self.tap("ap:2:n")
        t.join(3)
        self.assertFalse(out["r"][0])
        self.assertIn("denied", out["r"][1])

    def test_always_rule_skips_the_card_for_the_same_project_only(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap("ap:1:a")
        t.join(3)
        self.assertEqual(self.broker.ask(self.key, "Bash", {"command": "git push -f"}), (True, ""))
        self.assertEqual(len(self.tg.cards), 1)
        other = self.broker.register(7, "/var", "Claude")          # another project: asks again
        t, out = self.ask_async(key=other)
        self.wait_card(2)
        self.tap("ap:2:n")
        t.join(3)

    def test_unknown_key_is_denied_without_asking(self):
        allow, reason = self.broker.ask("forged", "Bash", {"command": "ls"})
        self.assertFalse(allow)
        self.assertEqual(self.tg.cards, [])

    def test_a_second_tap_and_a_foreign_chat_change_nothing(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap("ap:1:y", chat_id=8)                        # not the run's chat
        self.assertFalse(t.join(0.2) or out)
        self.tap("ap:1:n")
        t.join(3)
        self.tap("ap:1:y")
        self.assertEqual(self.tg.cbq[-1], "This request has already been answered")
        self.assertFalse(out["r"][0])

    def test_ending_the_run_denies_pending_requests(self):
        t, out = self.ask_async()
        self.wait_card()
        self.broker.unregister(self.key)
        t.join(3)
        self.assertEqual(out["r"], (False, "The task ended."))

    def test_timeout_denies_and_reminds_once(self):
        self.broker.timeout_sec, self.broker.remind_sec = 2, 1
        t, out = self.ask_async()
        t.join(5)
        self.assertFalse(out["r"][0])
        self.assertEqual(len([s for s in self.tg.sent if "waiting for your decision" in s]), 1)
        self.assertIn("No answer", self.tg.edits[-1][1])

    def test_socket_is_private(self):
        self.assertEqual(os.stat(self.broker.dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.broker.path).st_mode & 0o777, 0o600)

    def test_mcp_server_round_trip_over_the_socket(self):
        env = dict(os.environ, **self.broker.env(self.key))
        p = subprocess.Popen([sys.executable, MCP], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env=env)

        def rpc(mid, method, params=None):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method,
                                      "params": params or {}}) + "\n")
            p.stdin.flush()
            return json.loads(p.stdout.readline())
        init = rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(rpc(2, "tools/list")["result"]["tools"][0]["name"], "approve")
        threading.Timer(0.5, lambda: self.tap("ap:1:y")).start()
        res = rpc(3, "tools/call", {"name": "approve", "arguments": {
            "tool_name": "Bash", "input": {"command": "git push"}}})
        decision = json.loads(res["result"]["content"][0]["text"])
        self.assertEqual(decision, {"behavior": "allow", "updatedInput": {"command": "git push"}})
        self.assertIn("error", rpc(4, "nope"))
        p.stdin.close()
        p.wait(5)
        p.stdout.close()

    def test_mcp_server_without_a_broker_denies(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("KICKAGENTS_APPROVAL")}
        msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "approve", "arguments": {"tool_name": "Bash", "input": {}}}}) + "\n"
        r = subprocess.run([sys.executable, MCP], input=msg, capture_output=True, text=True,
                           env=env, timeout=10)
        decision = json.loads(json.loads(r.stdout)["result"]["content"][0]["text"])
        self.assertEqual(decision["behavior"], "deny")


if __name__ == "__main__":
    unittest.main()
