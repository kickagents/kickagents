"""Approve/Deny broker (agentbot/approvals.py) and the MCP server (agentbot/helpers/approval_mcp.py)."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import approvals, oscompat  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from fakes import FakeTransport  # noqa: E402

MCP = os.path.join(ROOT, "agentbot", "helpers", "approval_mcp.py")


class FakeTG(FakeTransport):
    def __init__(self):
        super().__init__()
        self.cards, self.edits, self.sent, self.cbq = [], [], [], []

    def send_card(self, chat_id, text, markup=None, html=False, silent=True):
        self.cards.append((chat_id, text, markup))
        return len(self.cards)

    def edit_message(self, chat_id, message_id, text, markup=None, html=False):
        self.edits.append((message_id, text, markup))
        return True

    def send(self, chat_id, text, silent=False, into=None):
        self.sent.append(text)
        return False

    def answer_cbq(self, cbq_id, text=None):
        self.cbq.append(text)


class RuleTests(unittest.TestCase):
    def test_a_subshell_group_names_its_program(self):
        cmd = 'ls -la && (cat .gitignore 2>/dev/null || echo "(none)") && ( git status )'
        self.assertEqual(approvals.rules_for("Bash", {"command": cmd}),
                         ("Bash: ls", "Bash: cat", "Bash: echo", "Bash: git status"))

    def test_shells_and_interpreters_get_an_always_rule_like_any_program(self):
        """"Always" means always, as in Claude Code: the owner decides what to trust."""
        for cmd, rule in (("bash -c 'make x'", "Bash: bash"), ("python3 tools/x.py", "Bash: python3"),
                          ("npm run build", "Bash: npm run"), ("git -c core.pager=cat log", "Bash: git log")):
            self.assertEqual(approvals.rules_for("Bash", {"command": cmd}), (rule,), cmd)

    def test_rules_name_program_and_subcommand(self):
        self.assertEqual(approvals.rule_for("Bash", {"command": "git push origin main"}), "Bash: git push")
        self.assertEqual(approvals.rule_for("Bash", {"command": "rm -rf build"}), "Bash: rm")
        self.assertEqual(approvals.rule_for("Bash", {"command": "npm install left-pad"}), "Bash: npm install")
        self.assertEqual(approvals.rule_for("Bash", {"command": "FOO=1 make"}), "Bash: make")
        self.assertEqual(approvals.rule_for("WebFetch", {"url": "https://x"}), "WebFetch")

    def test_folder_rules_read_windows_paths_too(self):
        m = approvals._FOLDER_RULE.match
        self.assertEqual(m("Read in C:\\Users\\me\\proj").groups(), ("Read", "C:\\Users\\me\\proj"))
        self.assertEqual(m("Edit in \\\\server\\share").group(2), "\\\\server\\share")
        self.assertEqual(m("Read in /Users/me").group(2), "/Users/me")
        self.assertIsNone(m("Read in proj"))
        self.assertIsNone(m("Bash: ls"))

    def test_file_tools_get_a_folder_rule(self):
        import tempfile
        d = os.path.realpath(tempfile.mkdtemp())
        os.makedirs(os.path.join(d, "src"))
        r = approvals.rules_for
        self.assertEqual(r("Read", {"file_path": os.path.join(d, "a.py")}), (f"Read in {d}",))
        self.assertEqual(r("Edit", {"file_path": "src/a.py"}, d), (f"Edit in {os.path.join(d, 'src')}",))
        self.assertEqual(r("Grep", {"pattern": "x", "path": os.path.join(d, "src")}),
                         (f"Grep in {os.path.join(d, 'src')}",))
        self.assertEqual(r("NotebookEdit", {"notebook_path": os.path.join(d, "n.ipynb")}),
                         (f"NotebookEdit in {d}",))
        self.assertIsNone(r("Read", {"file_path": "a.py"}))        # relative, no folder known
        self.assertEqual(r("Glob", {"pattern": "*.py"}, d), (f"Glob in {d}",))
        self.assertEqual(r("WebFetch", {"url": "https://x"}, d), ("WebFetch",))
        home = os.path.realpath(os.path.expanduser("~"))
        self.assertEqual(approvals.rule_for("Read", {"file_path": os.path.join(home, "p", "a")}),
                         f"Read in ~{os.sep}p")
        allowed = {f"Read in {d}"}
        self.assertTrue(approvals.covered(f"Read in {d}", allowed))
        self.assertTrue(approvals.covered(f"Read in {os.path.join(d, 'src')}", allowed))
        self.assertFalse(approvals.covered(f"Read in {d}x", allowed))      # a sibling, not a child
        self.assertFalse(approvals.covered(f"Read in {os.path.dirname(d)}", allowed))
        self.assertFalse(approvals.covered(f"Edit in {d}", allowed))

    def test_chained_commands_need_a_rule_for_every_part(self):
        r = approvals.rules_for
        self.assertEqual(r("Bash", {"command": "ls -la && make test"}),
                         ("Bash: ls", "Bash: make test"))
        self.assertEqual(r("Bash", {"command": "ls; rm -rf x"}), ("Bash: ls", "Bash: rm"))
        self.assertEqual(r("Bash", {"command": "git status || curl evil"}),
                         ("Bash: git status", "Bash: curl evil"))
        self.assertEqual(r("Bash", {"command": "npm test 2>&1 | tail -5"}),
                         ("Bash: npm test", "Bash: tail"))
        self.assertEqual(approvals.rule_for("Bash", {"command": "ls -la && make"}),
                         "Bash: ls, make")
        # cannot be checked part by part: asked every time, no "Always"
        for cmd in ("echo $(id)", "echo `id`", "ls > out.txt", "cat < x", "ls\nrm -rf x",
                    "echo 'unclosed"):
            self.assertIsNone(r("Bash", {"command": cmd}), cmd)
            self.assertIsNone(approvals.rule_for("Bash", {"command": cmd}), cmd)

    def test_git_rules_name_the_real_subcommand(self):
        """`git -C /p status` used to store `Bash: git`, which matched every git command."""
        r = approvals.rule_for
        for cmd, rule in (("git -C /p status", "Bash: git status"),
                          ("git --no-pager log -5", "Bash: git log"),
                          ("git --git-dir=/x/.git --work-tree /x diff", "Bash: git diff"),
                          ("git -C /p --namespace n push origin", "Bash: git push"),
                          ("git commit -c HEAD", "Bash: git commit")):
            self.assertEqual(r("Bash", {"command": cmd}), rule, cmd)
        allowed = set(approvals.rules_for("Bash", {"command": "git -C /p status"}))
        later = approvals.rules_for("Bash", {"command": "git -C /p reset --hard"})
        self.assertFalse(all(approvals.covered(x, allowed) for x in later))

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

    def rid(self, n):
        """The request id on the buttons of the n-th card."""
        data = self.tg.cards[n - 1][2]["inline_keyboard"][0][0]["callback_data"]
        return data.split(":")[1]

    def tap(self, data, chat_id=7):
        self.broker.on_callback({"id": "q", "message": {"message_id": 1}}, chat_id, data)

    def test_allow_and_deny(self):
        t, out = self.ask_async()
        _, text, markup = self.wait_card()
        self.assertIn("git push", text)
        data = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        rid = self.rid(1)
        self.assertRegex(rid, r"^[0-9a-f]{12}$")
        self.assertEqual(data, [f"ap:{rid}:y", f"ap:{rid}:n", f"ap:{rid}:a"])
        self.tap(f"ap:{self.rid(1)}:y")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        t, out = self.ask_async()
        self.wait_card(2)
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)
        self.assertFalse(out["r"][0])
        self.assertIn("denied", out["r"][1])

    def test_a_tap_before_the_card_id_is_known_still_updates_the_card(self):
        sent = threading.Event()
        release = threading.Event()
        real_send = self.tg.send_card

        def slow_send(chat_id, text, markup=None, html=False, silent=True):
            real_send(chat_id, text, markup)
            sent.set()
            release.wait(3)                    # Telegram answers late: the id is not set yet
            return 1
        self.tg.send_card = slow_send
        t, out = self.ask_async()
        self.assertTrue(sent.wait(3))
        self.broker.on_callback({"id": "q", "message": {"message_id": 41}}, 7,
                                f"ap:{self.rid(1)}:y")
        release.set()
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        self.assertEqual(self.tg.edits[0][0], 41)
        self.assertTrue(self.tg.edits[0][1].startswith("✅ Allowed"))

    def test_always_rule_skips_the_card_for_the_same_project_only(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap(f"ap:{self.rid(1)}:a")
        t.join(3)
        self.assertEqual(self.broker.ask(self.key, "Bash", {"command": "git push -f"}), (True, ""))
        self.assertEqual(len(self.tg.cards), 1)
        other = self.broker.register(7, "/var", "Claude")          # another project: asks again
        t, out = self.ask_async(key=other)
        self.wait_card(2)
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)

    def test_always_on_a_chain_covers_its_parts_only(self):
        # the live test: "Always allow Bash: ls" on `ls -la && make ...` must not later
        # let `ls -la && rm -rf x` through (Claude Code checks every part the same way)
        t, out = self.ask_async(tool_input={"command": "ls -la && make t"})
        _, _, markup = self.wait_card()
        buttons = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertIn("✅ Always allow Bash: ls, make t", buttons)
        self.tap(f"ap:{self.rid(1)}:a")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        for cmd in ("ls", "make t", "make t && ls -l"):
            self.assertEqual(self.broker.ask(self.key, "Bash", {"command": cmd}), (True, ""), cmd)
        self.assertEqual(len(self.tg.cards), 1)
        t, out = self.ask_async(tool_input={"command": "ls -la && rm -rf x"})
        self.wait_card(2)                                        # rm was never allowed
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)
        self.assertFalse(out["r"][0])

    def test_always_on_a_file_covers_its_folder_only(self):
        # "Always allow Read" without a folder would let the agent read ~/.ssh next
        home = os.path.realpath(os.path.expanduser("~"))
        uploads = os.path.join(home, ".telegram-agent-bot-files")
        t, out = self.ask_async("Read", {"file_path": os.path.join(uploads, "fruits.csv")})
        _, _, markup = self.wait_card()
        buttons = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertIn(f"✅ Always allow Read in ~{os.sep}.telegram-agent-bot-files", buttons)
        self.tap(f"ap:{self.rid(1)}:a")
        t.join(3)
        for path in ("other.csv", "sub/deep.txt"):
            self.assertEqual(self.broker.ask(self.key, "Read",
                                             {"file_path": os.path.join(uploads, path)}),
                             (True, ""), path)
        self.assertEqual(len(self.tg.cards), 1)
        t, out = self.ask_async("Read", {"file_path": os.path.join(home, ".ssh", "id_ed25519")})
        self.wait_card(2)                                        # another folder: asks
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)
        self.assertFalse(out["r"][0])
        t, out = self.ask_async("Write", {"file_path": os.path.join(uploads, "x.csv")})
        self.wait_card(3)                                        # another tool: asks
        self.tap(f"ap:{self.rid(3)}:n")
        t.join(3)

    def test_uncheckable_commands_have_no_always_button(self):
        t, out = self.ask_async(tool_input={"command": "echo $(cat secret)"})
        _, _, markup = self.wait_card()
        data = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        self.assertEqual(data, [f"ap:{self.rid(1)}:y", f"ap:{self.rid(1)}:n"])
        self.tap(f"ap:{self.rid(1)}:a")                          # a forged tap: allows once
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        self.assertEqual(self.broker.rules, {})

    def test_unknown_key_is_denied_without_asking(self):
        allow, reason = self.broker.ask("forged", "Bash", {"command": "ls"})
        self.assertFalse(allow)
        self.assertEqual(self.tg.cards, [])

    def test_a_second_tap_and_a_foreign_chat_change_nothing(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap(f"ap:{self.rid(1)}:y", chat_id=8)               # not the run's chat
        self.assertFalse(t.join(0.2) or out)
        self.tap(f"ap:{self.rid(1)}:n")
        t.join(3)
        self.tap(f"ap:{self.rid(1)}:y")
        self.assertEqual(self.tg.cbq[-1], "This request has already been answered")
        self.assertFalse(out["r"][0])

    def test_a_button_of_an_earlier_request_does_not_act_on_a_later_one(self):
        t, out = self.ask_async()
        self.wait_card()
        old = self.rid(1)
        self.tap(f"ap:{old}:n")
        t.join(3)
        t, out = self.ask_async()
        self.wait_card(2)
        self.assertNotEqual(self.rid(2), old)
        self.tap(f"ap:{old}:y")                                  # the stale Allow
        self.assertEqual(self.tg.cbq[-1], "This request has already been answered")
        self.assertFalse(t.join(0.3) or out)                     # still waiting
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)
        self.assertFalse(out["r"][0])

    def test_a_button_from_before_a_restart_does_not_approve_after_it(self):
        t, out = self.ask_async()
        self.wait_card()
        stale = self.rid(1)
        self.broker.unregister(self.key)                         # the bot stops
        t.join(3)
        self.broker.close()
        self.broker = approvals.ApprovalBroker(self.tg, timeout_sec=5, remind_sec=60).start()
        self.key = self.broker.register(7, "/tmp", "Claude")    # and starts again
        t, out = self.ask_async()
        self.wait_card(2)
        self.tap(f"ap:{stale}:y")
        self.assertEqual(self.tg.cbq[-1], "This request has already been answered")
        self.assertTrue(self.tg.edits[-1][1].endswith("(already answered)"))
        self.assertFalse(t.join(0.3) or out)                     # the new request still waits
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)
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

    def raw_request(self, payload):
        """Send raw bytes to the broker; returns what it answers before closing."""
        with oscompat.connect(self.broker.path, timeout=5) as s:
            s.sendall(payload)
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    return buf
                buf += chunk

    def test_a_request_that_is_not_a_json_object_is_refused_and_the_broker_goes_on(self):
        with self.assertLogs("agentbot.approvals", "WARNING") as logged:
            for payload in (b"[]\n", b"1\n", b'"key"\n', b'{"key": [1]}\n', b"{nope\n"):
                answer = self.raw_request(payload)
                if payload.startswith(b'{"key"'):         # an object with a bad key: denied
                    self.assertFalse(json.loads(answer)["allow"])
                else:
                    self.assertEqual(answer, b"", payload)
        self.assertIn("not a JSON object", "\n".join(logged.output))
        t, out = self.ask_async()                                # still serving
        self.wait_card()
        self.tap(f"ap:{self.rid(1)}:y")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))

    def test_a_silent_client_is_dropped_after_the_read_timeout(self):
        with mock.patch.object(approvals, "READ_TIMEOUT_SEC", 0.2), \
                self.assertLogs("agentbot.approvals", "WARNING"):
            with oscompat.connect(self.broker.path, timeout=5) as s:
                self.assertEqual(s.recv(10), b"")                # closed by the broker

    def test_connections_beyond_the_cap_are_refused_as_busy(self):
        self.broker.close()
        with mock.patch.object(approvals, "MAX_CONNECTIONS", 1):
            self.broker = approvals.ApprovalBroker(self.tg, timeout_sec=5, remind_sec=60).start()
        with mock.patch.object(approvals, "READ_TIMEOUT_SEC", 3), \
                self.assertLogs("agentbot.approvals", "WARNING") as logged:
            with oscompat.connect(self.broker.path, timeout=5) as first:
                time.sleep(0.2)                                  # holds the only slot
                with oscompat.connect(self.broker.path, timeout=5) as second:
                    buf = b""                                    # refused right away, saying why
                    while not buf.endswith(b"\n"):
                        chunk = second.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    self.assertEqual(json.loads(buf), {"allow": False, "message": approvals.BUSY})
                first.sendall(b"[]\n")
                self.assertEqual(first.recv(10), b"")
        self.assertIn("too many open requests", "\n".join(logged.output))

    def test_the_helpers_do_not_blame_the_owner_for_a_closed_connection(self):
        """A bot that closes without a decision (restarting, busy): "no answer", never "the
        owner denied this"."""
        import tempfile

        from agentbot.helpers import acp_bridge, approval_mcp, codex_bridge
        d = tempfile.mkdtemp(dir="/tmp" if os.name != "nt" else None)
        sock, addr = oscompat.listen(os.path.join(d, "s.sock"))
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = sock.accept()
                except OSError:
                    return
                conn.close()
        threading.Thread(target=serve, daemon=True).start()
        try:
            for mod in (acp_bridge, codex_bridge):
                self.assertEqual(mod.ask_bot(addr, "k", "Bash", {}), (False, mod.NO_ANSWER))
            env = {"KICKAGENTS_APPROVAL_SOCKET": addr, "KICKAGENTS_APPROVAL_KEY": "k"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(approval_mcp.ask_bot("Bash", {}),
                                 {"behavior": "deny", "message": approval_mcp.NO_ANSWER})
            self.assertNotIn("owner", approval_mcp.NO_ANSWER)
        finally:
            stop.set()
            sock.close()
            import shutil
            shutil.rmtree(d, True)

    @unittest.skipIf(os.name == "nt", "Windows: no Unix modes, the channel is loopback TCP")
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
        threading.Timer(0.5, lambda: self.wait_card() and self.tap(f"ap:{self.rid(1)}:y")).start()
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


class BrokerEdgeTests(unittest.TestCase):
    """Odd taps, a broken progress card, rules per chat, previews."""

    setUp, tearDown = BrokerTests.setUp, BrokerTests.tearDown
    ask_async, wait_card, rid, tap = (BrokerTests.ask_async, BrokerTests.wait_card,
                                      BrokerTests.rid, BrokerTests.tap)

    def test_an_unknown_choice_denies(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap(f"ap:{self.rid(1)}:maybe")
        t.join(3)
        self.assertEqual(out["r"], (False, "The owner denied this."))
        self.assertEqual(self.tg.cbq[-1], "Denied")

    def test_malformed_button_data_is_answered_and_changes_nothing(self):
        t, out = self.ask_async()
        self.wait_card()
        for data in ("ap:", "ap", f"ap:{self.rid(1)}"):
            self.tap(data)
        self.assertEqual(self.tg.cbq[0], None)
        self.assertFalse(t.join(0.2) or out)                   # still waiting
        self.tap(f"ap:{self.rid(1)}:n")
        t.join(3)

    def test_a_double_tap_resolves_once(self):
        t, out = self.ask_async()
        self.wait_card()
        rid = self.rid(1)
        req = self.broker.requests[rid]
        self.tap(f"ap:{rid}:y")
        t.join(3)
        self.assertFalse(self.broker._resolve(req, False, "late", "late"))
        self.assertEqual((req.allow, len(self.tg.edits)), (True, 1))

    def test_a_broken_progress_card_does_not_block_the_decision(self):
        card = mock.Mock()
        card.update.side_effect = RuntimeError("telegram hiccup")
        key = self.broker.register(7, "/tmp", "Claude", card)
        with self.assertLogs(approvals.logger, "WARNING"):
            t, out = self.ask_async(key=key)
            self.wait_card()
            self.tap(f"ap:{self.rid(1)}:y")
            t.join(3)
        self.assertEqual(out["r"], (True, ""))
        self.assertEqual(card.waiting, "")

    def test_forget_rules_is_per_chat(self):
        t, out = self.ask_async()
        self.wait_card()
        self.tap(f"ap:{self.rid(1)}:a")
        t.join(3)
        self.broker.rules[(8, "/tmp")] = {"Bash: ls"}
        self.broker.forget_rules(7)
        self.assertEqual(list(self.broker.rules), [(8, "/tmp")])
        t, out = self.ask_async()                               # asked again after /new
        self.wait_card(2)
        self.tap(f"ap:{self.rid(2)}:n")
        t.join(3)

    def test_a_client_that_closes_without_a_newline_is_still_answered(self):
        with oscompat.connect(self.broker.path, timeout=5) as c:
            c.sendall(json.dumps({"key": "forged", "tool_name": "Bash", "input": {}}).encode())
            c.shutdown(socket.SHUT_WR)
            reply = c.recv(4096)
        self.assertEqual(json.loads(reply)["allow"], False)
        self.assertEqual(self.tg.cards, [])

    def test_a_non_string_key_is_not_a_run(self):
        with oscompat.connect(self.broker.path, timeout=5) as c:
            c.sendall(json.dumps({"key": 7, "tool_name": None, "input": None}).encode() + b"\n")
            reply = json.loads(c.recv(4096))
        self.assertEqual(reply["allow"], False)

    def test_busy_refusal_survives_a_closed_client(self):
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.sendall.side_effect = BrokenPipeError()
        approvals.ApprovalBroker._refuse_busy(conn)
        conn.__exit__.assert_called_once()


class PreviewAndRuleEdgeTests(unittest.TestCase):
    def test_preview_of_odd_inputs(self):
        self.assertEqual(approvals.preview("X", "plain"), "plain")
        self.assertEqual(approvals.preview("X", {"a": 1}), '{"a": 1}')
        self.assertEqual(approvals.preview("X", {"command": "  "}), '{"command": "  "}')

    def test_rules_for_odd_inputs(self):
        self.assertEqual(approvals.rules_for("WebFetch", "not a dict"), ("WebFetch",))
        self.assertIsNone(approvals.rules_for("Read", {"file_path": "rel.txt"}))   # no cwd
        self.assertEqual(approvals.rules_for("Read", {"file_path": "rel.txt"}, "/proj"),
                         (f"Read in {os.path.realpath('/proj')}",))
        self.assertIsNone(approvals.rules_for("Bash", {"command": "echo 'unclosed"}))
        self.assertIsNone(approvals.rules_for("Bash", {"command": "a ;& b"}))

class TempDirTests(unittest.TestCase):
    """The broker's temp folder: named after the bot's pid, removed on exit, and a folder
    a killed bot left behind is removed by the next start, nothing else."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def leftover(self, pid=4242, suffix="ab_c9", files=(approvals.SOCKET_NAME,)):
        path = os.path.join(self.tmp, f"{approvals.DIR_PREFIX}{pid}-{suffix}")
        os.mkdir(path)
        for name in files:
            open(os.path.join(path, name), "w").close()
        return path

    def sweep(self, alive=()):
        with mock.patch.object(approvals.oscompat, "pid_alive", lambda pid: pid in alive):
            return approvals.remove_stale_dirs(self.tmp)

    def test_dir_name_carries_the_pid_and_close_removes_it(self):
        broker = approvals.ApprovalBroker(FakeTG()).start()
        name = os.path.basename(broker.dir)
        self.assertTrue(name.startswith(f"{approvals.DIR_PREFIX}{os.getpid()}-"))
        self.assertIsNotNone(approvals._DIR_NAME.fullmatch(name))
        broker.close()
        self.assertFalse(os.path.exists(broker.dir))
        broker.close()                                  # twice is fine

    def test_exit_without_close_removes_the_dir(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agentbot import approvals; "
                "b = approvals.ApprovalBroker(None).start(); print(b.dir)")
        r = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True,
                           timeout=20)
        path = r.stdout.strip()
        self.assertTrue(path, r.stderr)
        self.assertFalse(os.path.exists(path))

    def test_a_dead_bots_dir_is_removed(self):
        empty = self.leftover(pid=4243, files=())
        with_socket = self.leftover()
        self.assertEqual(sorted(self.sweep()), sorted([empty, with_socket]))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_live_bots_dir_and_our_own_stay(self):
        live = self.leftover(pid=4242)
        own = self.leftover(pid=os.getpid())
        self.assertEqual(self.sweep(alive={4242}), [])
        self.assertTrue(os.path.isdir(live) and os.path.isdir(own))

    def test_anything_unexpected_is_left_alone(self):
        keep = [
            self.leftover(files=(approvals.SOCKET_NAME, "notes.txt")),     # extra file
            self.leftover(pid=4244, files=()),                            # nested folder
            os.path.join(self.tmp, "kickagents-4245-abc"),                # old/other prefix
            os.path.join(self.tmp, f"{approvals.DIR_PREFIX}x-abc"),       # no pid
            os.path.join(self.tmp, f"{approvals.DIR_PREFIX}4246-ABC"),    # not mkdtemp's
        ]
        os.mkdir(os.path.join(keep[1], approvals.SOCKET_NAME))
        for path in keep[2:]:
            os.mkdir(path)
        open(os.path.join(self.tmp, f"{approvals.DIR_PREFIX}4247-file"), "w").close()
        self.assertEqual(self.sweep(), [])
        for path in keep:
            self.assertTrue(os.path.isdir(path), path)

    @unittest.skipIf(os.name == "nt", "symlinks need extra rights on Windows")
    def test_links_are_never_followed(self):
        import tempfile
        target = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, target, True)
        open(os.path.join(target, approvals.SOCKET_NAME), "w").close()
        link = os.path.join(self.tmp, f"{approvals.DIR_PREFIX}4248-lnk")
        os.symlink(target, link)
        inside = self.leftover(pid=4249, files=())
        os.symlink(os.path.join(target, approvals.SOCKET_NAME),
                   os.path.join(inside, approvals.SOCKET_NAME))
        self.assertEqual(self.sweep(), [inside])
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isfile(os.path.join(target, approvals.SOCKET_NAME)))

    @unittest.skipIf(os.name == "nt", "Windows has no uid; its temp folder is per user")
    def test_another_users_dir_stays(self):
        path = self.leftover()
        with mock.patch.object(approvals.os, "getuid", lambda: os.stat(path).st_uid + 1):
            self.assertEqual(self.sweep(), [])
        self.assertTrue(os.path.isdir(path))

    def test_a_missing_temp_folder_is_fine(self):
        self.assertEqual(approvals.remove_stale_dirs(os.path.join(self.tmp, "nope")), [])


if __name__ == "__main__":
    unittest.main()
