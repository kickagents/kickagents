"""bin/acp_bridge.py: Cursor over ACP with live permission prompts. The fake agent
(tests/integration/fake_agent.py in `acp` mode) plays `cursor-agent acp`; a tiny Unix socket
server plays the bot's approvals broker. The bridge output is fed to the real Cursor adapter."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import backends, oscompat  # noqa: E402
from agentbot.backends.base import is_auth_error  # noqa: E402
from agentbot.config import Config  # noqa: E402
from agentbot.state import ChatState  # noqa: E402

BRIDGE = os.path.join(ROOT, "bin", "acp_bridge.py")
FAKE = os.path.join(ROOT, "tests", "integration", "fake_agent.py")
# a short path for AF_UNIX socket names (Windows uses TCP, any temp folder works)
SHORT_TMP = None if os.name == "nt" else "/tmp"


class FakeBroker:
    """The bot side of the approvals socket: answers `allow` and records the requests."""

    def __init__(self, directory, allow=True):
        self.allow, self.requests = allow, []
        # a Unix socket, or 127.0.0.1 TCP on Windows: the address the bridge connects to
        self.sock, self.path = oscompat.listen(os.path.join(directory, "a.sock"))
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                self.requests.append(json.loads(buf.decode()))
                conn.sendall((json.dumps({"allow": self.allow, "message": "" if self.allow
                                          else "The owner denied this."}) + "\n").encode())

    def close(self):
        self.sock.close()


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="acp", dir=SHORT_TMP)
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.work)
        self.env = dict(os.environ, FAKE_ACP_STORE=os.path.join(self.tmp, "store.json"),
                        FAKE_AGENT_LOG=os.path.join(self.tmp, "calls.jsonl"))
        self.env.pop("KICKAGENTS_APPROVAL_SOCKET", None)
        self.env.pop("KICKAGENTS_APPROVAL_KEY", None)
        self.broker = None

    def tearDown(self):
        if self.broker:
            self.broker.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bridge(self, prompt, *extra, env=None, broker=True):
        argv = [sys.executable, BRIDGE, "--cwd", self.work, "--prompt", prompt, *extra]
        if broker and self.broker:
            argv += ["--approval-socket", self.broker.path, "--approval-key", "k1"]
        argv += ["--", sys.executable, FAKE, "acp"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                           env=dict(self.env, **(env or {})))
        events = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
        return r, events

    def adapter(self, events):
        lines = []
        sink = backends.Sink(lines.append)
        cursor = backends.get("cursor")
        for o in events:
            cursor.handle_event(o, sink)
        return sink, lines

    def test_text_is_aggregated_and_ends_with_a_result(self):
        r, events = self.bridge("hello there")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(lines, ["echo: hello there"])       # one message, not 7-char chunks
        self.assertEqual(sink.answer, "echo: hello there")
        self.assertTrue(sink.session.startswith("cursor-sess-"))
        self.assertEqual(sink.model, "fake-model")
        self.assertEqual(events[-1]["type"], "result")

    def test_tools_map_to_cursor_tool_calls_with_exit_codes(self):
        r, events = self.bridge("[[scenario:tool]] check")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(lines[0], "Let me look.")             # text flushed before the tool
        self.assertIn("💭 thinking…", lines)
        self.assertTrue(any(line.startswith("🔧 read") and "example.py" in line for line in lines),
                        lines)
        self.assertIn("🔧 Bash\n```sh\nmake test\n```", lines)
        self.assertTrue(any("exit 2: boom" in line for line in lines), lines)
        self.assertEqual(sink.answer, "**Done.** The file looks fine.")
        self.assertIn("/tmp/example.py", sink.touched)

    def test_permission_is_asked_in_the_chat_and_allowed(self):
        self.broker = FakeBroker(self.tmp, allow=True)
        r, events = self.bridge("[[scenario:perm]] push it")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.broker.requests, [{"key": "k1", "tool_name": "Bash",
                                                 "input": {"command": "git push origin main"}}])
        sink, _ = self.adapter(events)
        self.assertEqual(sink.answer, "ran: git push origin main")
        self.assertEqual(sink.blocked, [])

    def test_a_denied_permission_is_reported_not_offered_again(self):
        self.broker = FakeBroker(self.tmp, allow=False)
        r, events = self.bridge("[[scenario:block]] touch it")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertIn("  ⚠️ denied by the owner", lines)
        self.assertEqual(sink.blocked, [])                    # the owner already said no
        self.assertEqual(sink.answer, "I could not run touch probe.txt")

    def test_without_the_socket_permissions_are_rejected(self):
        r, events = self.bridge("[[scenario:permrm]] clean")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("approvals are not available", r.stderr)
        self.assertEqual(self.adapter(events)[0].answer, "I could not run rm -rf build")

    def test_auto_allow_answers_without_asking(self):
        self.broker = FakeBroker(self.tmp, allow=False)
        r, events = self.bridge("[[scenario:block]] touch it", "--auto-allow")
        self.assertEqual(self.broker.requests, [])
        self.assertEqual(self.adapter(events)[0].answer, "ran: touch probe.txt")

    def test_resume_loads_the_session_and_skips_the_replayed_history(self):
        _, first = self.bridge("[[scenario:memory]] one")
        sid = self.adapter(first)[0].session
        r, events = self.bridge("[[scenario:memory]] two", "--resume", sid)
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(sink.session, sid)
        self.assertFalse(any("OLD-REPLAY" in line for line in lines), lines)
        self.assertEqual(sink.answer, "history: [[scenario:memory]] one")

    def test_a_session_that_cannot_be_loaded_starts_a_new_one_with_a_note(self):
        r, events = self.bridge("hi", "--resume", "stream-json-session",
                                env={"FAKE_ACP_LOAD": "fail"})
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertIn("could not be reopened", lines[0])
        self.assertNotEqual(sink.session, "stream-json-session")
        self.assertEqual(sink.answer, "echo: hi")

    def test_model_selection_matches_the_cli_slug(self):
        _, events = self.bridge("hi", "--model", "gpt-fake")
        self.assertEqual(self.adapter(events)[0].model, "gpt-fake")
        r, events = self.bridge("hi", "--model", "nope")
        self.assertIn("not available", r.stderr)
        self.assertEqual(self.adapter(events)[0].model, "fake-model")

    def test_not_logged_in_is_an_auth_error(self):
        r, events = self.bridge("hi", env={"FAKE_ACP_AUTH": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertFalse(any(e.get("type") == "result" for e in events))
        self.assertTrue(is_auth_error(r.stderr), r.stderr)

    def test_agent_crash_ends_without_a_result(self):
        r, events = self.bridge("[[scenario:crash]] boom")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(any(e.get("type") == "result" for e in events))
        self.assertIn("the agent exited", r.stderr)

    def test_missing_agent_binary(self):
        r = subprocess.run([sys.executable, BRIDGE, "--prompt", "x", "--", "/nonexistent/agent",
                            "acp"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot start", r.stderr)


class ArgvTests(unittest.TestCase):
    def cfg(self, **kw):
        base = Config(bot_token="x", allowed_ids={1}, start_dir="/tmp", home_dir="/tmp",
                      default_backend="", permission_mode="acceptEdits", allowed_tools="",
                      disallowed_tools="", max_budget_usd="", timeout_sec=0, max_prompt_len=8000,
                      stream_flush_sec=3.0, tg_style="", log_path="/tmp/x.log",
                      claude_bin="claude", cursor_bin="cursor-agent", codex_bin="codex",
                      api="https://api/")
        import dataclasses
        return dataclasses.replace(base, **kw)

    def test_approvals_run_cursor_through_the_bridge(self):
        cursor, st = backends.get("cursor"), ChatState(cwd="/repo")
        st.cursor_model = "gpt-fake"
        argv = cursor.build_argv(self.cfg(approvals=True), "task", "/repo", "SID", st)
        self.assertEqual(argv[:2], [sys.executable, BRIDGE])
        self.assertEqual(argv[-3:], ["--", "cursor-agent", "acp"])
        self.assertEqual(argv[argv.index("--resume") + 1], "SID")
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-fake")
        self.assertNotIn("--auto-allow", argv)
        with_key = cursor.approval_argv(argv, "/s.sock", "KEY")
        i = with_key.index("--")
        self.assertEqual(with_key[i - 4:i], ["--approval-socket", "/s.sock",
                                             "--approval-key", "KEY"])
        st.allow_all_once = True                     # same ACP session, prompts auto-answered
        self.assertIn("--auto-allow", cursor.build_argv(self.cfg(approvals=True), "t", "/r",
                                                        "SID", st))

    def test_no_bridge_without_approvals_or_with_the_sandbox(self):
        cursor, st = backends.get("cursor"), ChatState(cwd="/repo")
        off = cursor.build_argv(self.cfg(approvals=False), "t", "/repo", None, st)
        self.assertEqual(off[:2], ["cursor-agent", "-p"])
        self.assertIn("--force", off)
        self.assertEqual(cursor.approval_argv(off, "/s", "k"), off)
        sandboxed = cursor.build_argv(self.cfg(approvals=True, sandbox=True), "t", "/r", None, st)
        self.assertEqual(sandboxed[:2], ["cursor-agent", "-p"])
        self.assertEqual(sandboxed[sandboxed.index("--sandbox") + 1], "enabled")

    def test_a_session_continues_the_way_it_was_made(self):
        import hashlib
        import tempfile
        from unittest import mock
        cursor, st = backends.get("cursor"), ChatState(cwd="/repo")
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            digest = hashlib.md5(os.path.realpath("/repo").encode()).hexdigest()
            os.makedirs(os.path.join(home, ".cursor", "chats", digest, "OLD"))
            os.makedirs(os.path.join(home, ".cursor", "acp-sessions", "NEW"))
            self.assertEqual(cursor.session_store("OLD", "/repo"), "chat")
            self.assertEqual(cursor.session_store("NEW", "/repo"), "acp")
            self.assertEqual(cursor.session_store("../x", "/repo"), "")
            old = cursor.build_argv(self.cfg(approvals=True), "t", "/repo", "OLD", st)
            self.assertEqual(old[:2], ["cursor-agent", "-p"])      # a `-p` chat stays `-p`
            self.assertEqual(old[old.index("--resume") + 1], "OLD")
            new = cursor.build_argv(self.cfg(approvals=True), "t", "/repo", "NEW", st)
            self.assertEqual(new[:2], [sys.executable, BRIDGE])
            # "allow everything" (approvals off): an ACP session still goes through the
            # bridge, every prompt answered yes; `-p --resume` would not find it
            off = cursor.build_argv(self.cfg(approvals=False), "t", "/repo", "NEW", st)
            self.assertEqual(off[:2], [sys.executable, BRIDGE])
            self.assertIn("--auto-allow", off)
            self.assertEqual(cursor.approval_argv(off, "/s", "k")[-2:], ["cursor-agent", "acp"])
            old_off = cursor.build_argv(self.cfg(approvals=False), "t", "/repo", "OLD", st)
            self.assertEqual(old_off[:2], ["cursor-agent", "-p"])
            self.assertIn("--force", old_off)


if __name__ == "__main__":
    unittest.main()
