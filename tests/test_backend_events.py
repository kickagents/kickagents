"""Event parsing edge cases of the Claude and Codex adapters and the shared Backend
helpers: errors, usage, rate limits, background tasks, footers, skills, auth status.

Every test uses fresh backend instances (the registry ones keep caches) and an isolated
HOME so nothing from the developer's ~/.claude or ~/.codex leaks in."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import backends
from agentbot.backends import base
from agentbot.backends.claude import ClaudeBackend
from agentbot.backends.codex import CodexBackend, _reset_epoch_suffix
from agentbot.config import Config
from agentbot.state import ChatState


def cfg(**kw):
    c = Config(
        bot_token="x", allowed_ids={1}, start_dir="/tmp", home_dir="/tmp",
        default_backend="", permission_mode="acceptEdits", allowed_tools="",
        disallowed_tools="", max_budget_usd="", timeout_sec=0, max_prompt_len=8000,
        stream_flush_sec=3.0, tg_style="", log_path="/tmp/x.log", claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex", api="https://api/",
    )
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def sink():
    lines = []
    return backends.Sink(lines.append), lines


def run_result(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        self.home = self._home.name
        p = mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home})
        p.start()
        self.addCleanup(p.stop)

    def put(self, rel, text):
        path = os.path.normpath(os.path.join(self.home, rel))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


# --------------------------------------------------------------------------- #
# Shared helpers / Backend defaults
# --------------------------------------------------------------------------- #

class BaseHelperTests(unittest.TestCase):
    def test_hint_is_emitted_once(self):
        s, lines = sink()
        s.hint("a")
        s.hint("b")
        self.assertEqual(lines, ["a"])

    def test_short_input_variants(self):
        self.assertEqual(base._short_input(None), "")
        self.assertEqual(base._short_input({}), "")
        self.assertEqual(base._short_input({"file_path": "/a/b/c.py"}), "· c.py")
        self.assertEqual(base._short_input({"path": "/a/b/"}), "· /a/b/")    # no basename
        self.assertEqual(base._short_input({"query": "x\ny"}), "· x y")
        self.assertEqual(base._short_input({"other": " ", "zzz": "val"}), "· val")
        self.assertEqual(base._short_input({"n": 3}), "")
        self.assertEqual(len(base._short_input({"prompt": "p" * 500})), 102)

    def test_emit_tool_without_input_and_with_paths(self):
        s, lines = sink()
        base._emit_tool(s, "Read", None)
        base._emit_tool(s, "Edit", {"file_path": " /x/y.txt ", "notebook_path": ""})
        base._emit_tool(s, None, {"command": "ls -la"})
        self.assertEqual(lines[0], "🔧 Read")
        self.assertEqual(lines[1], "🔧 Edit · y.txt")
        self.assertIn("```sh\nls -la\n```", lines[2])
        self.assertIn("cmd", lines[2])
        self.assertEqual(s.touched, {"/x/y.txt"})

    def test_note_paths_ignores_non_dicts(self):
        s, _ = sink()
        base._note_paths(s, ["/a"])
        self.assertEqual(s.touched, set())

    def test_auth_and_limit_markers(self):
        self.assertTrue(base.is_auth_error("Error: 401 Unauthorized"))
        self.assertTrue(base.is_auth_error(None, "Please log in first"))
        self.assertFalse(base.is_auth_error("all good", None))
        self.assertTrue(base.is_limit_text("Too Many Requests"))
        self.assertFalse(base.is_limit_text())

    def test_talk_about_errors_is_not_an_error(self):
        self.assertFalse(base.is_auth_error("numbers: 399 400 401 402"))
        self.assertTrue(base.is_auth_error("unexpected status 401 Unauthorized: Missing bearer"))
        self.assertTrue(base.is_limit_answer("Claude AI usage limit reached|1765300000"))
        self.assertTrue(base.is_limit_answer("5-hour limit reached ∙ resets 7pm"))
        self.assertTrue(base.is_limit_answer("You've hit your usage limit"))
        self.assertFalse(base.is_limit_answer("The API has a rate limit; the quota resets at 9."))
        self.assertFalse(base.is_limit_answer("limit reached " + "x" * 300))

    def test_usage_input_tokens_across_schemas(self):
        self.assertIsNone(base._usage_input_tokens(None))
        self.assertIsNone(base._usage_input_tokens({"output_tokens": 4}))
        self.assertEqual(base._usage_input_tokens(
            {"inputTokens": 10, "cacheReadTokens": 5, "cacheWriteTokens": 1}), 16)
        self.assertEqual(base._usage_input_tokens(
            {"input_tokens": 3, "cache_read_input_tokens": "x"}), 3)

    def test_context_line(self):
        self.assertEqual(base._context_line(None, 100), "📚 context: unavailable")
        self.assertEqual(base._context_line(5, 0), "📚 context: unavailable")
        self.assertEqual(base._context_line("abc", 100), "📚 context: unavailable")
        self.assertEqual(base._context_line(50000, 100000), "📚 context: 50.0k / 100.0k (50%)")
        self.assertIn("(999%)", base._context_line(10 ** 9, 1000))

    def test_window_from_name_and_effort_split(self):
        self.assertEqual(base._window_from_name("Grok 4.7 256K Extra"), 256000)
        self.assertEqual(base._window_from_name("model 1M"), 1000000)
        self.assertEqual(base._window_from_name("1.5m ctx"), 1500000)
        self.assertIsNone(base._window_from_name(None))
        self.assertEqual(base._split_model_effort("gpt-5-high"), ("gpt-5", "high"))
        self.assertEqual(base._split_model_effort("o3 max"), ("o3", "max"))
        self.assertEqual(base._split_model_effort("high"), ("high", ""))
        self.assertEqual(base._split_model_effort("sonnet"), ("sonnet", ""))
        self.assertEqual(base._split_model_effort(None), ("", ""))

    def test_backend_free_defaults(self):
        b = base.Backend()
        st = ChatState(cwd="/tmp")
        with self.assertRaises(NotImplementedError):
            b.build_argv(cfg(), "p", "/tmp", None, st)
        with self.assertRaises(NotImplementedError):
            b.bin(cfg())
        s, _ = sink()
        self.assertIsNone(b.handle_event({}, s))
        self.assertEqual(b.footer(s, st, cfg()), [])
        self.assertEqual(b.footer_basic(s, st, cfg()), [])
        self.assertEqual((b.usage_report(), b.usage_line()), ("", ""))
        self.assertEqual(b.translate("/x", st), "/x")
        self.assertEqual((b.list_models(cfg()), b.list_efforts(cfg(), "m")), ([], []))
        self.assertEqual(b.effort_label(cfg(), st, "m"), "default")
        self.assertIn("model default", b.effort_note("m"))
        self.assertEqual((b.list_sessions("/tmp"), b.menu_extras("/tmp", st)), ([], []))
        self.assertIn("no usage endpoint", b.limits_message(cfg(), st))
        self.assertEqual(b.limit_reset_epoch(cfg()), 0.0)
        self.assertIsNone(b.login_argv(cfg()))
        self.assertEqual(b.auth_status(cfg()), (True, ""))
        self.assertEqual(b.last_output("/tmp", "s"), "")

    def test_registry_falls_back_to_claude(self):
        self.assertEqual(backends.get("nope").name, "claude")
        self.assertEqual(backends.get("codex").name, "codex")


# --------------------------------------------------------------------------- #
# Claude
# --------------------------------------------------------------------------- #

class ClaudeTurnTests(unittest.TestCase):
    def feed(self, events):
        b, sk = ClaudeBackend(), sink()[0]
        for o in events:
            b.handle_event(o, sk)
        return sk

    def test_turn_for_an_old_notice_is_skipped(self):
        sk = self.feed([
            {"type": "system", "subtype": "task_notification", "task_id": "t", "status": "stopped"},
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "result", "subtype": "success", "result": "", "session_id": "s"}])
        self.assertIsNone(sk.result)                    # not the end: the user's turn follows
        b = ClaudeBackend()
        b.handle_event({"type": "system", "subtype": "init", "session_id": "s"}, sk)
        b.handle_event({"type": "result", "subtype": "success", "result": "hi",
                        "session_id": "s"}, sk)
        self.assertEqual(sk.answer, "hi")

    def test_a_notice_inside_the_turn_is_a_normal_callback(self):
        sk = self.feed([
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "system", "subtype": "task_notification", "task_id": "t", "status": "done"},
            {"type": "result", "subtype": "success", "result": "done", "session_id": "s"}])
        self.assertEqual(sk.answer, "done")

    def test_context_is_the_last_call_not_the_sum_of_the_turn(self):
        sk = self.feed([
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "message": {"content": [], "usage": {
                "input_tokens": 5, "cache_read_input_tokens": 70000}}},
            {"type": "assistant", "message": {"content": [], "usage": {
                "input_tokens": 3, "cache_read_input_tokens": 71000}}},
            {"type": "result", "subtype": "success", "result": "x", "session_id": "s",
             "usage": {"input_tokens": 8, "cache_read_input_tokens": 141000},
             "modelUsage": {"m": {"inputTokens": 8, "cacheReadInputTokens": 141000,
                                  "contextWindow": 200000}}}])
        self.assertEqual(sk.last_usage, {"input_tokens": 71003})
        self.assertEqual(sk.context_window, 200000)


class ClaudeArgvTests(unittest.TestCase):
    def test_full_argv(self):
        st = ChatState(cwd="/tmp", claude_model="opus", claude_effort=" high ")
        c = cfg(tg_style="STYLE", allowed_tools="Read Bash", disallowed_tools="WebFetch",
                max_budget_usd=" 2.5 ")
        argv = ClaudeBackend().build_argv(c, "do it", "/tmp", "sess-1", st)
        self.assertEqual(argv[:3], ["claude", "-p", "--output-format"])
        self.assertEqual(argv[-2:], ["--", "do it"])              # the prompt is last
        for pair in (["--model", "opus"], ["--effort", "high"],
                     ["--append-system-prompt", "STYLE"], ["--resume", "sess-1"],
                     ["--disallowedTools", "WebFetch"], ["--max-budget-usd", "2.5"]):
            i = argv.index(pair[0])
            self.assertEqual(argv[i:i + 2], pair)
        i = argv.index("--allowedTools")
        self.assertEqual(argv[i + 1:i + 3], ["Read", "Bash"])
        self.assertEqual(ClaudeBackend().bin(c), "claude")

    def test_minimal_argv_has_no_optional_flags(self):
        argv = ClaudeBackend().build_argv(cfg(), "p", "/tmp", None, ChatState(cwd="/tmp"))
        for flag in ("--model", "--effort", "--resume", "--allowedTools",
                     "--disallowedTools", "--max-budget-usd", "--append-system-prompt"):
            self.assertNotIn(flag, argv)


class ClaudeEventTests(unittest.TestCase):
    def setUp(self):
        self.b = ClaudeBackend()
        self.s, self.lines = sink()

    def ev(self, o):
        self.b.handle_event(o, self.s)

    def test_assistant_tool_use_and_blank_text(self):
        self.ev({"type": "assistant", "session_id": "S1", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "make"}},
            {"type": "text", "text": "   "},
            {"type": "text", "text": "Done."},
            {"type": "thinking", "thinking": "hmm"},
        ]}})
        self.assertEqual(self.s.session, "S1")
        self.assertEqual(len(self.lines), 2)
        self.assertIn("make", self.lines[0])
        self.assertEqual(self.s.partial, "Done.")

    def test_assistant_without_message_is_harmless(self):
        self.ev({"type": "assistant"})
        self.assertEqual(self.lines, [])

    def test_user_tool_error_is_surfaced(self):
        self.ev({"type": "user", "message": {"content": [
            "plain string",
            {"type": "tool_result", "is_error": False},
            {"type": "tool_result", "is_error": True},
        ]}})
        self.assertEqual(self.lines, ["  ⚠️ tool returned an error"])

    def test_api_retry_notice_once_per_turn(self):
        for _ in range(5):
            self.ev({"type": "system", "subtype": "api_retry"})
        self.assertEqual(len(self.lines), 1)
        self.assertTrue(self.s.retried)

    def test_commands_changed_is_ignored(self):
        # Claude Code 2.1.358 sometimes sends it after init (seen by record.py --check)
        self.ev({"type": "system", "subtype": "commands_changed", "session_id": "S1"})
        self.assertEqual(self.lines, [])
        self.assertEqual((self.s.inits, self.s.stale_turns, self.s.retried), (0, 0, False))

    def test_system_init_captures_model(self):
        self.ev({"type": "system", "subtype": "init", "model": "claude-x"})
        self.assertEqual(self.s.model, "claude-x")
        self.assertEqual(self.lines, [])

    def test_background_task_lifecycle(self):
        self.ev({"type": "system", "subtype": "task_started", "task_id": "t1",
                 "description": "build"})
        self.ev({"type": "system", "subtype": "task_started", "task_id": "t2"})
        self.assertTrue(self.s.bg_seen)
        self.assertEqual(self.s.bg_active, {"t1": "build", "t2": "t2"})
        self.ev({"type": "system", "subtype": "task_notification", "task_id": "t1",
                 "summary": "build passed"})
        self.ev({"type": "system", "subtype": "task_notification", "task_id": "t2",
                 "status": "failed"})
        self.assertEqual(self.s.bg_active, {})
        self.assertEqual(self.lines[-2:], ["🔔 build passed", "🔔 background task failed"])

    def test_a_foreground_command_reported_as_a_task_is_not_a_background_task(self):
        # Claude's PowerShell tool on Windows: task_started with is_backgrounded false
        self.ev({"type": "system", "subtype": "task_started", "task_id": "f1",
                 "description": "Run python", "is_backgrounded": False, "task_type": "local_bash"})
        self.ev({"type": "system", "subtype": "task_notification", "task_id": "f1",
                 "status": "completed", "summary": "Run python"})
        self.assertFalse(self.s.bg_seen)
        self.assertEqual(self.s.bg_active, {})
        self.assertEqual(self.lines, [])

    def test_background_tasks_changed_is_authoritative(self):
        self.s.bg_active = {"old": "x"}
        self.ev({"type": "system", "subtype": "background_tasks_changed", "tasks": [
            {"task_id": "a", "description": "A"}, {"description": "no id"}]})
        self.assertEqual(self.s.bg_active, {"a": "A"})
        self.ev({"type": "system", "subtype": "background_tasks_changed", "tasks": None})
        self.assertEqual(self.s.bg_active, {})
        self.assertTrue(self.s.bg_seen)

    def test_unknown_notification_task_is_harmless(self):
        self.ev({"type": "system", "subtype": "task_notification", "task_id": "zzz"})
        self.assertEqual(self.lines, ["🔔 background task None"])

    def test_rate_limit_events_are_recorded(self):
        before = time.time()
        self.ev({"type": "rate_limit_event", "rate_limit_info": {
            "rateLimitType": "five_hour", "utilization": 0.4}})
        self.ev({"type": "rate_limit_event", "rate_limit_info": None})
        self.ev({"type": "rate_limit_event", "rate_limit_info": {"status": "ok"}})
        self.assertEqual(self.s.usage, {"five_hour": {"rateLimitType": "five_hour",
                                                      "utilization": 0.4}})
        info = self.b.rate_limit_info["five_hour"]
        self.assertGreaterEqual(info["seen_at"], before)
        self.assertEqual(info["utilization"], 0.4)

    def test_result_with_null_text_keeps_session(self):
        self.ev({"type": "system", "session_id": "S0"})
        self.ev({"type": "result", "result": None, "session_id": None})
        self.assertEqual(self.s.answer, "")
        self.assertEqual(self.s.session, "S0")

    def test_result_usage_and_largest_model_usage_win(self):
        self.ev({"type": "result", "result": "  hi  ", "effort": "max",
                 "usage": {"input_tokens": 10, "cache_read_input_tokens": 90},
                 "modelUsage": {
                     "haiku": {"inputTokens": 5, "contextWindow": 200000},
                     "opus": {"inputTokens": 1000, "cacheReadInputTokens": 500,
                              "context_window": 1000000},
                     "junk": "not a dict"}})
        self.assertEqual(self.s.answer, "hi")
        self.assertEqual(self.s.model, "opus")
        self.assertEqual(self.s.context_window, 1000000)
        self.assertEqual(self.s.last_usage, {"input_tokens": 1500})
        self.assertEqual(self.s.usage["cache_read_input_tokens"], 90)
        self.assertEqual(self.s.effort, "max")

    def test_the_turns_model_is_the_one_init_named_not_the_biggest_in_the_session(self):
        # opus did most of the session, then the owner switched to sonnet
        self.ev({"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"})
        self.ev({"type": "result", "result": "ok", "modelUsage": {
            "claude-opus-5-5": {"inputTokens": 90000, "contextWindow": 1000000},
            "claude-sonnet-5-5": {"inputTokens": 3000, "contextWindow": 200000}}})
        self.assertEqual(self.s.model, "claude-sonnet-5-5")
        self.assertEqual(self.s.context_window, 200000)
        self.assertEqual(self.s.last_usage, {"input_tokens": 3000})
        self.assertEqual(self.b.seen_models, {"sonnet": "claude-sonnet-5-5"})

    def test_result_with_odd_model_usage(self):
        self.ev({"type": "result", "model_usage": ["not", "a", "dict"],
                 "usage": {"output_tokens": 3}})
        self.assertEqual(self.s.last_usage, {})
        self.ev({"type": "result", "model_usage": {"m": {"output_tokens": 1}}})
        self.assertEqual(self.s.model, "m")
        self.assertIsNone(self.s.context_window)
        self.assertEqual(self.s.last_usage, {})

    def test_footer_lines(self):
        st = ChatState(cwd="/tmp", claude_effort="low")
        self.ev({"type": "result", "result": "ok", "total_cost_usd": 0.12345,
                 "permission_denials": [{"tool": "Bash"}, {"tool": "Write"}],
                 "modelUsage": {"sonnet": {"inputTokens": 2000, "contextWindow": 200000}}})
        foot = self.b.footer(self.s, st, cfg())
        self.assertEqual(foot[0], "🧠 model: sonnet · effort: low")
        self.assertEqual(foot[1], "📚 context: 2.0k / 200.0k (1%)")
        self.assertEqual(foot[2], "📊 limits: unavailable")
        self.assertIn("Tools blocked: 2 (acceptEdits)", foot[3])
        self.assertIn("~$0.1235", foot[4])
        self.assertEqual(self.b.footer_basic(self.s, st, cfg()), [foot[0]])

    def test_footer_without_result(self):
        foot = self.b.footer(self.s, ChatState(cwd="/tmp"), cfg())
        self.assertEqual(foot[0], "🧠 model: (default) · effort: default")
        self.assertEqual(len(foot), 3)

    def test_footer_prefers_pro_usage_report(self):
        with mock.patch.object(ClaudeBackend, "usage_line", return_value="📊 5h 3%"):
            foot = self.b.footer(self.s, ChatState(cwd="/tmp"), cfg())
        self.assertEqual(foot[2], "📊 5h 3%")


class ClaudeSkillTests(IsolatedHome):
    def test_skills_from_home_and_project_become_menu_entries(self):
        os.makedirs(os.path.join(self.home, ".claude", "skills", "my-skill"))
        os.makedirs(os.path.join(self.home, ".claude", "skills", ".hidden"))
        os.makedirs(os.path.join(self.home, ".claude", "skills", "new"))   # clashes
        self.put(".claude/skills/not-a-dir", "x")
        with tempfile.TemporaryDirectory() as proj:
            os.makedirs(os.path.join(proj, ".claude", "skills", "Proj-Tool"))
            b = ClaudeBackend()
            names = b.discover_skills(proj)
            self.assertIn("my-skill", names)
            self.assertIn("Proj-Tool", names)
            self.assertIn("review", names)                 # built-ins
            self.assertNotIn(".hidden", names)
            self.assertNotIn("not-a-dir", names)
            st = ChatState(cwd=proj)
            cmds = b.menu_extras(proj, st)
        tg_names = [c["command"] for c in cmds]
        self.assertIn("my_skill", tg_names)
        self.assertIn("proj_tool", tg_names)
        self.assertNotIn("new", tg_names)
        self.assertEqual(st.skillmap["my_skill"], "/my-skill")
        self.assertEqual(b.translate("/my_skill fix the bug", st), "/my-skill fix the bug")
        self.assertEqual(b.translate("/MY_SKILL", st), "/my-skill")
        self.assertEqual(b.translate("/unknown x", st), "/unknown x")
        self.assertEqual(b.translate("plain", st), "plain")

    def test_translate_without_skillmap(self):
        st = SimpleNamespace()
        self.assertEqual(ClaudeBackend().translate("/x", st), "/x")


class ClaudeAuthTests(unittest.TestCase):
    def status(self, result=None, exc=None):
        def fake_run(argv, **kw):
            self.argv = argv
            if exc:
                raise exc
            return result
        # resolve_argv finds a real claude.exe on a machine that has one (Windows): not here
        with mock.patch("agentbot.backends.claude.subprocess.run", fake_run), \
                mock.patch("agentbot.backends.claude.oscompat.resolve_argv", lambda a: a):
            return ClaudeBackend().auth_status(cfg())

    def test_logged_in_with_email(self):
        ok, text = self.status(run_result(json.dumps({"loggedIn": True, "email": "a@b"})))
        self.assertEqual((ok, text), (True, "logged in as a@b"))
        self.assertEqual(self.argv, ["claude", "auth", "status", "--json"])

    def test_logged_out(self):
        self.assertEqual(self.status(run_result('{"loggedIn": false}')),
                         (False, "not logged in"))

    def test_non_json_output_is_shown(self):
        self.assertEqual(self.status(run_result("Error: boom\n", "")), (False, "Error: boom"))
        self.assertEqual(self.status(run_result("", "boom")), (False, "not logged in"))

    def test_missing_cli(self):
        ok, text = self.status(exc=FileNotFoundError("claude"))
        self.assertFalse(ok)
        self.assertIn("couldn't run claude auth status", text)

    def test_timeout(self):
        ok, _ = self.status(exc=subprocess.TimeoutExpired("claude", 20))
        self.assertFalse(ok)

    def test_login_argv(self):
        self.assertEqual(ClaudeBackend().login_argv(cfg()), ["claude", "auth", "login"])


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #

class CodexArgvAuthTests(unittest.TestCase):
    def test_effort_and_bin(self):
        st = ChatState(cwd="/tmp", codex_effort="high")
        argv = CodexBackend().build_argv(cfg(approvals=False), "p", "/tmp", None, st)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertEqual(argv[-1], "p")
        self.assertEqual(CodexBackend().bin(cfg()), "codex")

    def test_allow_all_once_overrides_sandbox_and_approvals(self):
        st = ChatState(cwd="/tmp", allow_all_once=True)
        argv = CodexBackend().build_argv(cfg(approvals=False, sandbox=True), "p", "/tmp", "T", st)
        self.assertEqual(argv[:4], ["codex", "exec", "resume", "T"])
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        live = CodexBackend().build_argv(cfg(approvals=True, sandbox=True), "p", "/tmp", "T", st)
        self.assertIn("--auto-allow", live)                      # same session, answers yes
        self.assertEqual(live[live.index("--resume") + 1], "T")

    def status(self, result=None, exc=None):
        def fake_run(argv, **kw):
            if exc:
                raise exc
            return result
        with mock.patch("agentbot.backends.codex.subprocess.run", fake_run):
            return CodexBackend().auth_status(cfg())

    def test_auth_status(self):
        self.assertEqual(self.status(run_result("Logged in using ChatGPT\n")),
                         (True, "Logged in using ChatGPT"))
        self.assertFalse(self.status(run_result("", "Not logged in", 0))[0])
        self.assertFalse(self.status(run_result("weird", "", 1))[0])
        ok, text = self.status(exc=OSError("nope"))
        self.assertFalse(ok)
        self.assertIn("couldn't run codex login status", text)


class CodexEventTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.b = CodexBackend()
        self.s, self.lines = sink()

    def ev(self, o):
        self.b.handle_event(o, self.s)

    def test_thread_started_keeps_previous_session_when_missing(self):
        self.s.session = "old"
        self.ev({"type": "thread.started"})
        self.assertEqual(self.s.session, "old")
        self.ev({"type": "thread.started", "thread_id": "new"})
        self.assertEqual(self.s.session, "new")

    def test_item_started_only_for_commands(self):
        self.ev({"type": "item.started", "item": {"type": "command_execution",
                                                  "command": "pytest -q"}})
        self.ev({"type": "item.started", "item": {"type": "reasoning"}})
        self.assertEqual(len(self.lines), 1)
        self.assertIn("pytest -q", self.lines[0])

    def test_failed_command_needing_approval_is_blocked(self):
        self.ev({"type": "item.completed", "item": {
            "type": "command_execution", "status": "failed", "command": "rm -rf build",
            "aggregated_output": "Rejected: requires APPROVAL"}})
        self.ev({"type": "item.completed", "item": {
            "type": "command_execution", "status": "failed", "command": "false",
            "aggregated_output": "exit 1"}})
        self.ev({"type": "item.completed", "item": {
            "type": "command_execution", "status": "declined"}})
        self.assertEqual(self.s.blocked, ["rm -rf build", "command"])
        self.assertEqual(self.lines, ["⛔ not allowed: rm -rf build", "⛔ not allowed: command"])

    def test_messages_reasoning_files_and_mcp(self):
        self.ev({"type": "item.completed", "item": {"type": "agent_message", "text": " "}})
        self.ev({"type": "item.completed", "item": {"type": "reasoning"}})
        self.ev({"type": "item.completed", "item": {"type": "reasoning"}})
        self.ev({"type": "item.completed", "item": {"type": "file_change", "changes": [
            {"path": "/r/a.py", "kind": "update"}, {"path": "/r/b.py"}]}})
        self.ev({"type": "item.completed", "item": {"type": "mcp_tool_call",
                                                    "server": "gh", "tool": "search"}})
        self.ev({"type": "item.completed", "item": {"type": "agent_message", "text": "one"}})
        self.ev({"type": "item.completed", "item": {"type": "agent_message", "text": "two"}})
        self.assertEqual(self.lines, ["💭 thinking…", "✏️ /r/a.py, /r/b.py",
                                      "🔧 gh/search", "one", "two"])
        self.assertEqual(self.s.touched, {"/r/a.py", "/r/b.py"})
        self.assertEqual(self.s.answer, "two")              # the last message is the answer
        self.assertEqual(self.s.partial, "onetwo")

    def test_file_change_with_null_changes_is_ignored(self):
        self.ev({"type": "item.completed", "item": {"type": "file_change", "changes": None}})

    def test_errors(self):
        self.ev({"type": "turn.failed", "error": {"message": "stream disconnected"}})
        self.assertEqual(self.s.err, "stream disconnected")
        self.ev({"type": "error", "message": "Reconnecting... 1/5"})
        self.assertEqual(self.s.err, "Reconnecting... 1/5")
        self.ev({"type": "error"})
        self.assertIsNone(self.s.err)

    def test_turn_completed_merges_usage(self):
        self.ev({"type": "turn.completed"})
        self.assertTrue(self.s.result)
        self.assertEqual(self.s.usage, {})
        self.ev({"type": "turn.completed", "usage": {"input_tokens": 7}})
        self.assertEqual(self.s.usage, {"input_tokens": 7})

    def test_thread_settings_and_collaboration_mode_effort(self):
        self.ev({"type": "event_msg", "payload": {
            "type": "thread_settings_applied",
            "thread_settings": {"model": "gpt-a",
                                "collaboration_mode": {"settings": {"reasoning_effort": "low"}}}}})
        self.assertEqual((self.s.model, self.s.effort), ("gpt-a", "low"))
        self.ev({"type": "turn_context", "payload": {"reasoning_effort": "medium"}})
        self.assertEqual((self.s.model, self.s.effort), ("gpt-a", "medium"))
        self.ev({"type": "turn_context", "payload": None})
        self.ev({"type": "event_msg", "payload": {"type": "thread_settings_applied"}})
        self.assertEqual(self.s.effort, "medium")

    def test_token_count_without_info(self):
        self.ev({"type": "event_msg", "payload": {"type": "token_count", "info": None}})
        self.ev({"type": "event_msg", "payload": {"type": "other"}})
        self.ev({"type": "event_msg"})
        self.assertEqual((self.s.usage, self.s.last_usage, self.s.rate_limits), ({}, {}, {}))


class CodexFooterTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.b = CodexBackend()
        self.s, _ = sink()
        self.st = ChatState(cwd="/tmp")

    def models(self, *items):
        self.put(".codex/models_cache.json", json.dumps({"models": list(items)}))

    def test_fallbacks_from_config_and_models_cache(self):
        self.put(".codex/config.toml", 'other = 1\n model = "gpt-cfg"\n')
        self.models("junk", {"slug": "gpt-cfg", "display_name": "GPT Cfg",
                             "default_reasoning_level": "medium", "context_window": 100000})
        self.s.usage = {"input_tokens": 20000}
        foot = self.b.footer(self.s, self.st, cfg())
        self.assertEqual(foot[0], "🧠 model: GPT Cfg · effort: medium")
        self.assertEqual(foot[1], "📚 context: 20.0k / 100.0k (20%)")  # total within window
        self.assertEqual(foot[2], "📊 limits: unavailable")
        self.assertEqual(self.b.footer_basic(self.s, self.st, cfg()), [foot[0]])
        self.assertEqual(self.b.effort_label(cfg(), self.st, "gpt-cfg"), "medium")

    def test_cumulative_total_far_above_window_is_not_shown_as_context(self):
        self.models({"slug": "m", "context_window": 1000})
        self.s.model = "m"
        self.s.usage = {"input_tokens": 5000}
        self.assertEqual(self.b.footer(self.s, self.st, cfg())[1], "📚 context: unavailable")

    def test_configured_effort_and_state_effort(self):
        self.put(".codex/config.toml", 'model_reasoning_effort = "xhigh"\n')
        self.assertEqual(self.b.effort_label(cfg(), self.st, "m"), "xhigh")
        self.assertIn("effort: xhigh", self.b.footer_basic(self.s, self.st, cfg())[0])
        self.st.codex_effort = "low"
        self.assertEqual(self.b.effort_label(cfg(), self.st, "m"), "low")
        self.assertIn("effort: low", self.b.footer_basic(self.s, self.st, cfg())[0])

    def test_nothing_known(self):
        self.assertEqual(self.b.footer_basic(self.s, self.st, cfg()),
                         ["🧠 model: (default) · effort: unknown"])
        self.assertEqual(self.b.effort_label(cfg(), self.st, "(default)"), "default")
        self.assertEqual(self.b.effort_label(cfg(), self.st, "x"), "default")

    def test_broken_models_cache_is_ignored(self):
        self.put(".codex/models_cache.json", "{broken")
        self.s.model = "m"
        self.assertEqual(self.b.footer_basic(self.s, self.st, cfg()),
                         ["🧠 model: m · effort: unknown"])

    def test_hydrate_skips_without_session_or_when_complete(self):
        self.s.model, self.s.effort = "m", "low"
        self.s.context_window, self.s.rate_limits = 10, {"x": {}}
        self.s.session = "S"
        with mock.patch.object(CodexBackend, "_session_file",
                               side_effect=AssertionError("must not look")):
            self.b._hydrate_status_from_session(self.s)

    def test_hydrate_skips_garbage_lines_and_missing_files(self):
        self.s.session = "abc"
        self.b._hydrate_status_from_session(self.s)            # no sessions dir at all
        path = self.put(".codex/sessions/2026/01/rollout-abc.jsonl",
                        "garbage\n" + json.dumps({"type": "turn_context",
                                                  "payload": {"model": "from-file"}}) + "\n")
        self.b._hydrate_status_from_session(self.s)
        self.assertEqual(self.s.model, "from-file")
        self.assertEqual(self.b._session_file("abc"), path)      # cached hit
        os.remove(path)
        self.s.model = ""
        self.b._hydrate_status_from_session(self.s)              # stale cache, no file
        self.assertEqual(self.s.model, "")

    def test_hydrate_unreadable_file(self):
        self.s.session = "abc"
        with mock.patch.object(CodexBackend, "_session_file", return_value=self.home):
            self.b._hydrate_status_from_session(self.s)          # a directory: OSError
        self.assertEqual(self.s.model, "")

    def test_session_file_cache_is_bounded(self):
        self.assertEqual(self.b._session_file(None), "")
        self.b._session_paths = {str(i): "/gone" for i in range(300)}
        path = self.put(".codex/sessions/rollout-zz.jsonl", "")
        self.assertEqual(self.b._session_file("zz"), path)
        self.assertEqual(self.b._session_paths, {"zz": path})


class CodexRateLimitTests(unittest.TestCase):
    FAR = 4102444800                                   # 2100-01-01

    def line(self, limits):
        return CodexBackend()._rate_limits_line(limits)

    def test_labels_by_window(self):
        line = self.line({
            "a": {"used_percent": 1, "window_minutes": 2880},
            "b": {"used_percent": 2, "window_minutes": 120},
            "c": {"used_percent": 3, "window_minutes": 45},
            "primary": {"used_percent": 4, "window_minutes": 300},
        })
        self.assertTrue(line.startswith("📊 limits: 5h 4%"))
        for part in ("2d 1%", "2h 2%", "45m 3%"):
            self.assertIn(part, line)

    def test_labels_without_window(self):
        self.assertEqual(self.line({"secondary": {"used_percent": 9}}), "📊 limits: weekly 9%")
        self.assertIn("weekly 9%", self.line({"x": {"used_percent": 9, "resets_at": self.FAR}}))
        self.assertEqual(self.line({"custom": {"used_percent": 9}}), "📊 limits: custom 9%")
        self.assertEqual(self.line({None: {"used_percent": 9}}), "📊 limits: limit 9%")

    def test_invalid_entries_are_dropped(self):
        self.assertEqual(self.line(None), "")
        self.assertEqual(self.line({"primary": "x", "secondary": {"used_percent": None},
                                    "z": {"used_percent": "lots"}}), "")

    def test_duplicate_label_keeps_first(self):
        line = self.line({"primary": {"used_percent": 10},
                          "p2": {"used_percent": 20, "window_minutes": 300}})
        self.assertEqual(line, "📊 limits: 5h 10%")

    def test_reset_suffix(self):
        self.assertEqual(_reset_epoch_suffix(None), "")
        self.assertEqual(_reset_epoch_suffix("soon"), "")
        self.assertEqual(_reset_epoch_suffix(1.7e12), "")           # milliseconds by mistake
        self.assertRegex(_reset_epoch_suffix(1000), r"^ \(resets \w{3} \d\d:\d\d\)$")
        self.assertRegex(_reset_epoch_suffix(time.time() + 600), r", in (9|10)m\)$")
        self.assertRegex(_reset_epoch_suffix(time.time() + 7500), r", in 2h \d+m\)$")

    def test_reset_suffix_survives_overflow(self):
        self.assertEqual(_reset_epoch_suffix("inf"), "")


if __name__ == "__main__":
    unittest.main()
