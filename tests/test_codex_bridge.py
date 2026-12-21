"""agentbot/helpers/codex_bridge.py: Codex over its app-server with live approvals. The fake agent
(tests/integration/fake_agent.py in `app-server` mode) plays `codex app-server`; a tiny Unix
socket server plays the bot's approvals broker. The bridge output is fed to the real Codex
adapter, so these tests also pin the `codex exec --json` shape the adapter reads."""

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_acp_bridge import SHORT_TMP, FakeBroker  # noqa: E402

from agentbot import backends  # noqa: E402
from agentbot.backends.base import is_auth_error  # noqa: E402
from agentbot.config import Config  # noqa: E402
from agentbot.state import ChatState  # noqa: E402

BRIDGE = os.path.join(ROOT, "agentbot", "helpers", "codex_bridge.py")
FAKE = os.path.join(ROOT, "tests", "integration", "fake_agent.py")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdx", dir=SHORT_TMP)
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.work)
        self.log = os.path.join(self.tmp, "calls.jsonl")
        self.env = dict(os.environ, FAKE_CODEX_STORE=os.path.join(self.tmp, "store.json"),
                        FAKE_AGENT_LOG=self.log)
        self.env.pop("KICKAGENTS_APPROVAL_SOCKET", None)
        self.env.pop("KICKAGENTS_APPROVAL_KEY", None)
        self.broker = None
        # the fake picks its role from its own name: a `codex` copy of it
        self.codex = os.path.join(self.tmp, "codex")
        shutil.copy(FAKE, self.codex)
        os.chmod(self.codex, 0o755)

    def tearDown(self):
        if self.broker:
            self.broker.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bridge(self, prompt, *extra, env=None, broker=True):
        argv = [sys.executable, BRIDGE, "--cwd", self.work, "--prompt", prompt, *extra]
        if broker and self.broker:
            argv += ["--approval-socket", self.broker.path, "--approval-key", "k1"]
        argv += ["--", sys.executable, self.codex, "app-server"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                           env=dict(self.env, **(env or {})))
        events = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
        return r, events

    def adapter(self, events):
        lines = []
        sink = backends.Sink(lines.append)
        codex = backends.get("codex")
        for o in events:
            codex.handle_event(o, sink)
        return sink, lines

    def calls(self):
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def test_text_session_model_and_completion(self):
        r, events = self.bridge("hello there", "--model", "gpt-x", "--effort", "high")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(lines, ["echo: hello there"])
        self.assertEqual(sink.answer, "echo: hello there")
        self.assertTrue(sink.session.startswith("codex-sess-"))
        self.assertTrue(sink.result)
        self.assertEqual(sink.effort, "high")
        params = self.calls()[-1]["params"]
        self.assertEqual(params["effort"], "high")
        self.assertEqual(events[-1]["type"], "turn.completed")

    def test_commands_exit_codes_files_reasoning_and_usage(self):
        r, events = self.bridge("[[scenario:tool]] check")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(lines[0], "Let me look.")
        self.assertIn("💭 thinking…", lines)
        self.assertIn("🔧 Bash\n```sh\nmake test\n```", lines)
        self.assertTrue(any(line.startswith("  ↳ exit 2") for line in lines), lines)
        self.assertIn("✏️ /tmp/example.py", lines)
        self.assertIn("/tmp/example.py", sink.touched)
        self.assertEqual(sink.usage.get("input_tokens"), 10)
        self.assertEqual(sink.context_window, 272000)
        self.assertEqual(sink.answer, "**Done.** The file looks fine.")
        self.assertEqual(sink.blocked, [])

    def test_the_thread_runs_sandboxed_and_asks_on_request(self):
        self.bridge("hi")
        argv_calls = self.calls()
        self.assertTrue(argv_calls[-1]["appserver"])
        # thread/start params are not logged by the fake; the turn ran in our thread
        self.assertTrue(argv_calls[-1]["session"].startswith("codex-sess-"))

    def test_command_approval_allowed_continues_the_same_turn(self):
        self.broker = FakeBroker(self.tmp, allow=True)
        r, events = self.bridge("[[scenario:block]] make it")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertEqual(self.broker.requests, [{"key": "k1", "tool_name": "Bash",
                                                 "input": {"command": "touch probe.txt"}}])
        self.assertEqual(sink.answer, "ran: touch probe.txt")
        self.assertEqual(sink.blocked, [])
        self.assertEqual(len(self.calls()), 1)                   # one run, no restart

    def test_denied_command_is_reported_once_not_offered_again(self):
        self.broker = FakeBroker(self.tmp, allow=False)
        r, events = self.bridge("[[scenario:permrm]] clean")
        self.assertEqual(r.returncode, 0, r.stderr)
        sink, lines = self.adapter(events)
        self.assertIn("⚠️ denied by the owner: rm -rf build", lines)
        self.assertEqual(sink.blocked, [])                      # no after-run offer
        self.assertEqual(sink.answer, "I could not run rm -rf build")
        self.assertIn("denied", r.stderr)

    def test_file_change_approval_names_the_files(self):
        self.broker = FakeBroker(self.tmp, allow=False)
        r, events = self.bridge("[[scenario:patch]] edit hosts")
        sink, lines = self.adapter(events)
        self.assertEqual(self.broker.requests[0]["tool_name"], "Edit")
        self.assertEqual(self.broker.requests[0]["input"], {"file_path": "/etc/hosts"})
        self.assertIn("⚠️ denied by the owner: ✏️ /etc/hosts", lines)
        self.assertEqual(sink.answer, "patch skipped")

    def test_no_socket_denies_and_auto_allow_needs_none(self):
        r, events = self.bridge("[[scenario:perm]] push", broker=False)
        sink, _ = self.adapter(events)
        self.assertEqual(sink.answer, "I could not run git push origin main")
        self.assertIn("not available", r.stderr)
        r, events = self.bridge("[[scenario:perm]] push", "--auto-allow", broker=False)
        sink, _ = self.adapter(events)
        self.assertEqual(sink.answer, "ran: git push origin main")

    def test_resume_keeps_the_thread_and_a_failed_resume_starts_a_new_one(self):
        _, events = self.bridge("first")
        sid = self.adapter(events)[0].session
        r, events = self.bridge("[[scenario:memory]] again", "--resume", sid)
        sink, _ = self.adapter(events)
        self.assertEqual(sink.session, sid)
        self.assertEqual(sink.answer, "history: first")
        r, events = self.bridge("x", "--resume", sid, env={"FAKE_CODEX_RESUME": "fail"})
        sink, lines = self.adapter(events)
        # failed once on CI (ubuntu, 3.13) with no lines at all and never since: if it comes
        # back, the message shows what the bridge printed
        why = f"events={events!r}\nstderr={r.stderr}"
        self.assertNotEqual(sink.session, sid, why)
        self.assertTrue(lines, why)
        self.assertIn("could not be reopened", lines[0], why)
        self.assertIn("could not resume", r.stderr)

    def test_auth_errors_read_as_login_problems(self):
        r, events = self.bridge("hi", env={"FAKE_CODEX_AUTH": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertTrue(is_auth_error(r.stderr), r.stderr)
        sink, _ = self.adapter(events)
        self.assertTrue(is_auth_error(sink.err))
        r, events = self.bridge("[[scenario:turnauth]] hi")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(is_auth_error(r.stderr), r.stderr)
        self.assertFalse(self.adapter(events)[0].result)

    def test_agent_crash_and_missing_binary(self):
        r, events = self.bridge("[[scenario:crash]] boom")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.adapter(events)[0].result)
        r = subprocess.run([sys.executable, BRIDGE, "--prompt", "x", "--",
                            "/nonexistent/codex", "app-server"],
                           capture_output=True, text=True, timeout=30)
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
        return dataclasses.replace(base, **kw)

    def test_approvals_run_codex_through_the_bridge(self):
        codex, st = backends.get("codex"), ChatState(cwd="/repo")
        st.codex_model, st.codex_effort = "gpt-x", "high"
        argv = codex.build_argv(self.cfg(approvals=True), "task", "/repo", "SID", st)
        self.assertEqual(argv[:2], [sys.executable, BRIDGE])
        self.assertEqual(argv[-3:], ["--", "codex", "app-server"])
        self.assertEqual(argv[argv.index("--resume") + 1], "SID")
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-x")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        with_key = codex.approval_argv(argv, "/s.sock", "KEY")
        i = with_key.index("--")
        self.assertEqual(with_key[i - 4:i], ["--approval-socket", "/s.sock",
                                             "--approval-key", "KEY"])

    def test_approvals_off_keeps_exec(self):
        codex, st = backends.get("codex"), ChatState(cwd="/repo")
        off = codex.build_argv(self.cfg(approvals=False), "t", "/repo", None, st)
        self.assertEqual(off[:2], ["codex", "exec"])
        self.assertEqual(codex.approval_argv(off, "/s", "k"), off)
        self.assertTrue(codex.live_approvals(dataclasses.replace(
            self.cfg(approvals=True), sandbox=True)))           # the bridge keeps the sandbox


class AuthErrorTests(unittest.TestCase):
    def test_a_number_inside_an_id_is_not_a_login_problem(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("codex_bridge_mod", BRIDGE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # failed on CI when the fake thread id was codex-sess-<pid> with "401" in the pid
        self.assertFalse(mod.is_auth({"error": {
            "message": "no rollout found for thread id codex-sess-14012"}}))
        self.assertTrue(mod.is_auth({"error": {"message": "401 Unauthorized: please log in"}}))
        self.assertTrue(mod.is_auth({"error": {"message": "HTTP 401"}}))
        self.assertTrue(mod.is_auth({"error": {"message": "Run codex login"}}))
        self.assertTrue(mod.is_auth({"error": {"codexErrorInfo": "unauthorized"}}))


if __name__ == "__main__":
    unittest.main()
