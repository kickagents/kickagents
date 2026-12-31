import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import backends
from agentbot.config import Config
from agentbot.state import ChatState


def cfg():
    return Config(
        bot_token="x", allowed_ids={1}, start_dir="/tmp", home_dir="/tmp",
        default_backend="", permission_mode="acceptEdits", allowed_tools="Read Bash", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=3.0,
        tg_style="STYLE", log_path="/tmp/x.log", claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex",
        api="https://api/",
    )


def sink():
    lines = []
    s = backends.Sink(lines.append)
    return s, lines


def subprocess_result(stdout, returncode=0):
    return mock.Mock(stdout=stdout, stderr="", returncode=returncode)


class ArgvTests(unittest.TestCase):
    def test_backends_omit_model_flags_until_model_is_selected(self):
        st = ChatState(cwd="/repo")

        claude = backends.get("claude").build_argv(cfg(), "hi", "/repo", None, st)
        cursor = backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st)
        codex = backends.get("codex").build_argv(cfg(), "hi", "/repo", None, st)

        self.assertNotIn("--model", claude)
        self.assertNotIn("--model", cursor)
        self.assertNotIn("-m", codex)

    def test_claude_argv(self):
        st = ChatState(cwd="/repo")
        st.claude_model = "opus"
        st.claude_effort = "high"
        argv = backends.get("claude").build_argv(cfg(), "hi", "/repo", "SID", st)
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertIn("--resume", argv)
        self.assertIn("SID", argv)
        self.assertIn("--append-system-prompt", argv)
        self.assertIn("--allowedTools", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_claude_may_read_the_uploads_folder(self):
        st = ChatState(cwd="/repo")
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("agentbot.config.upload_dir", return_value=d):
                argv = backends.get("claude").build_argv(cfg(), "hi", "/repo", None, st)
                self.assertEqual(argv[argv.index("--add-dir") + 1], d)
            with mock.patch("agentbot.config.upload_dir", return_value=d + "/missing"):
                argv = backends.get("claude").build_argv(cfg(), "hi", "/repo", None, st)
                self.assertNotIn("--add-dir", argv)        # nothing sent yet: no folder

    def test_cursor_argv_skips_auto_model(self):
        st = ChatState(cwd="/repo")
        st.cursor_model = "auto"
        argv = backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st)
        self.assertNotIn("--model", argv)          # "auto" must not be passed

    def test_cursor_argv_applies_advertised_effort_variant(self):
        st = ChatState(cwd="/repo")
        st.cursor_model = "gpt-test"
        st.cursor_effort = "high"
        argv = backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st)

        self.assertEqual(argv[argv.index("--model") + 1], "gpt-test-high")

    def test_cursor_full_variant_keeps_its_own_effort(self):
        # a full variant already names its effort: no second suffix (grok-4.7-medium-medium)
        for model in ("grok-4.7-medium", "grok-4.7-medium-fast", "gpt-5.1-high",
                      "claude-4.6-opus-high-thinking", "muse-ember-1.1-minimal", "gpt-6-sol-none"):
            with self.subTest(model=model):
                st = ChatState(cwd="/repo")
                st.cursor_model = model
                st.cursor_effort = "medium"
                argv = backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st)
                self.assertEqual(argv[argv.index("--model") + 1], model)

    def test_cursor_family_still_gets_the_saved_effort(self):
        for model, want in (("gpt-5.3-codex", "gpt-5.3-codex-high"), ("composer-2.5", "composer-2.5-high")):
            with self.subTest(model=model):
                st = ChatState(cwd="/repo")
                st.cursor_model = model
                st.cursor_effort = "high"
                argv = backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st)
                self.assertEqual(argv[argv.index("--model") + 1], want)

    def test_cursor_auto_sends_no_model(self):
        st = ChatState(cwd="/repo")
        st.cursor_model = "auto"
        st.cursor_effort = "high"
        self.assertNotIn("--model", backends.get("cursor").build_argv(cfg(), "hi", "/repo", None, st))

    def test_cursor_effort_label_prefers_the_models_own_effort(self):
        st = ChatState(cwd="/repo")
        st.cursor_effort = "medium"
        backend = backends.get("cursor")
        self.assertEqual(backend.effort_label(cfg(), st, "grok-4.7-high"), "high")
        self.assertEqual(backend.effort_label(cfg(), st, "gpt-5.3-codex"), "medium")

    def test_approval_options_go_before_the_prompt(self):
        from agentbot.backends.base import add_options
        argv = backends.get("claude").build_argv(cfg(), "-x", "/repo", None, ChatState(cwd="/repo"))
        out = add_options(argv, ["--mcp-config", "{}", "--permission-prompt-tool", "t"])
        self.assertEqual(out[-2:], ["--", "-x"])
        self.assertEqual(out[-6:-2], ["--mcp-config", "{}", "--permission-prompt-tool", "t"])
        self.assertEqual(add_options(["a", "b"], ["c"]), ["a", "b", "c"])

    def test_codex_argv_resume_and_model(self):
        st = ChatState(cwd="/repo")
        st.codex_model = "gpt-5.2-codex"
        st.codex_effort = "xhigh"
        import dataclasses
        argv = backends.get("codex").build_argv(dataclasses.replace(cfg(), approvals=False),
                                                "task", "/repo", "SID", st)
        self.assertEqual(argv[:3], ["codex", "exec", "resume"])
        self.assertIn("-m", argv)
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        self.assertEqual(argv[-2:], ["--", "task"])  # prompt is last, after `--`

    def test_a_prompt_that_looks_like_an_option_stays_the_prompt(self):
        import dataclasses
        st = ChatState(cwd="/repo")
        off, on = dataclasses.replace(cfg(), approvals=False), dataclasses.replace(cfg(), approvals=True)
        for prompt in ("-v", "--help", "- fix the list", "--"):
            for name in ("claude", "cursor"):         # `-p` flag, prompt last after `--`
                argv = backends.get(name).build_argv(off, prompt, "/repo", "S", st)
                self.assertEqual(argv[1], "-p", name)
                self.assertEqual(argv[-2:], ["--", prompt], name)
                self.assertEqual(argv.index("--"), len(argv) - 2, name)
        for prompt in ("-v", "--help", "- fix the list"):
            codex = backends.get("codex").build_argv(off, prompt, "/repo", None, st)
            self.assertEqual(codex[-2:], ["--", prompt])
            self.assertEqual(codex.count(prompt), 1)
            for name in ("codex", "cursor"):          # the bridges: one `--prompt=` token
                argv = backends.get(name).build_argv(on, prompt, "/repo", None, st)
                self.assertIn("--prompt=" + prompt, argv, name)
                self.assertNotIn(prompt, argv, name)

    def test_approvals_restrict_cursor_and_codex_until_the_owner_allows_once(self):
        import dataclasses
        on, off = dataclasses.replace(cfg(), approvals=True), dataclasses.replace(cfg(), approvals=False)
        st = ChatState(cwd="/repo")
        cursor, codex = backends.get("cursor"), backends.get("codex")
        self.assertNotIn("--force", cursor.build_argv(on, "t", "/repo", None, st))
        self.assertIn("acp", cursor.build_argv(on, "t", "/repo", None, st))     # asks live
        self.assertEqual(codex.build_argv(on, "t", "/repo", None, st)[-2:],
                         ["codex", "app-server"])                             # asks live
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox",
                         codex.build_argv(on, "t", "/repo", None, st))
        st.allow_all_once = True                     # "Allow and continue"
        self.assertIn("--auto-allow", cursor.build_argv(on, "t", "/repo", None, st))
        self.assertIn("--auto-allow", codex.build_argv(on, "t", "/repo", None, st))
        st.allow_all_once = False                    # approvals off: the old full-auto mode
        self.assertIn("--force", cursor.build_argv(off, "t", "/repo", None, st))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox",
                      codex.build_argv(off, "t", "/repo", None, st))

    def test_blocked_actions_are_collected_from_cursor_and_codex_streams(self):
        from agentbot.backends import Sink
        sink = Sink(lambda line: None)
        backends.get("cursor").handle_event({"type": "tool_call", "subtype": "completed",
            "tool_call": {"shellToolCall": {"args": {"command": "touch probe.txt"},
                          "result": {"rejected": {"command": "touch probe.txt", "reason": ""}}}}}, sink)
        backends.get("cursor").handle_event({"type": "tool_call", "subtype": "completed",
            "tool_call": {"editToolCall": {"args": {"path": "/etc/hosts"},
                          "result": {"permissionDenied": {"path": "/etc/hosts"}}}}}, sink)
        backends.get("codex").handle_event({"type": "item.completed", "item": {
            "type": "command_execution", "command": "curl x", "status": "declined",
            "exit_code": -1, "aggregated_output": "rejected"}}, sink)
        backends.get("codex").handle_event({"type": "item.completed", "item": {
            "type": "command_execution", "command": "false", "status": "failed",
            "exit_code": 1, "aggregated_output": ""}}, sink)          # a plain failure
        self.assertEqual(sink.blocked, ["touch probe.txt", "/etc/hosts", "curl x"])

    def test_sandbox_setting_keeps_agents_in_their_sandbox(self):
        import dataclasses
        c = dataclasses.replace(cfg(), sandbox=True)
        st = ChatState(cwd="/repo")
        live = backends.get("codex").build_argv(c, "task", "/repo", "SID", st)
        self.assertEqual(live[-2:], ["codex", "app-server"])     # the bridge keeps the sandbox
        codex = backends.get("codex").build_argv(dataclasses.replace(c, approvals=False),
                                                 "task", "/repo", "SID", st)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex)
        self.assertIn('sandbox_mode="workspace-write"', codex)
        self.assertIn('approval_policy="never"', codex)
        self.assertEqual(codex[-1], "task")
        cursor = backends.get("cursor").build_argv(c, "hi", "/repo", None, st)
        self.assertEqual(cursor[cursor.index("--sandbox") + 1], "enabled")

class EventTests(unittest.TestCase):
    def test_claude_result_assembles_answer_and_session(self):
        s, _ = sink()
        b = backends.get("claude")
        b.handle_event({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b.py"}}]}}, s)
        b.handle_event({"type": "result", "result": "final answer",
                        "session_id": "abc123"}, s)
        self.assertEqual(s.answer, "final answer")
        self.assertEqual(s.session, "abc123")
        self.assertTrue(s.result)

    def test_codex_assembles_from_items(self):
        s, _ = sink()
        b = backends.get("codex")
        b.handle_event({"type": "thread.started", "thread_id": "th-1"}, s)
        b.handle_event({"type": "item.completed",
                        "item": {"type": "agent_message", "text": "codex says hi"}}, s)
        b.handle_event({"type": "turn.completed",
                        "usage": {"input_tokens": 10, "output_tokens": 2}}, s)
        self.assertEqual(s.session, "th-1")
        self.assertEqual(s.answer, "codex says hi")
        self.assertTrue(s.result)
        self.assertEqual(s.usage["input_tokens"], 10)

    def test_codex_footer_shows_model_context_and_limits(self):
        s, _ = sink()
        b = backends.get("codex")
        b.handle_event({"type": "turn_context",
                        "payload": {"model": "gpt-test", "effort": "high"}}, s)
        b.handle_event({"type": "event_msg", "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {"input_tokens": 999999, "output_tokens": 42},
                "last_token_usage": {"input_tokens": 63000},
                "model_context_window": 272000,
            },
            "rate_limits": {
                "primary": {"used_percent": 11, "window_minutes": 300,
                            "resets_at": 4102444800},
                "secondary": {"used_percent": 30, "window_minutes": 10080,
                              "resets_at": 4102444800},
            },
        }}, s)
        b.handle_event({"type": "turn.completed",
                        "usage": {"input_tokens": 999999, "output_tokens": 42}}, s)

        with mock.patch.object(type(b), "_session_file", return_value=""):
            text = "\n".join(b.footer(s, ChatState(cwd="/repo"), cfg()))

        self.assertIn("model: gpt-test", text)
        self.assertIn("effort: high", text)
        self.assertIn("context: 63.0k / 272.0k (23%)", text)
        self.assertIn("5h 11%", text)
        self.assertIn("weekly 30%", text)
        self.assertNotIn("tokens:", text)

    def test_codex_footer_labels_limit_by_window_minutes_not_key(self):
        s, _ = sink()
        b = backends.get("codex")
        b.handle_event({"type": "turn_context",
                        "payload": {"model": "gpt-test", "effort": "high"}}, s)
        b.handle_event({"type": "event_msg", "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 1000},
                "model_context_window": 10000,
            },
            "rate_limits": {
                "primary": {"used_percent": 31, "window_minutes": 10080,
                            "resets_at": 4102444800},
            },
        }}, s)

        with mock.patch.object(type(b), "_session_file", return_value=""):
            text = "\n".join(b.footer(s, ChatState(cwd="/repo"), cfg()))

        self.assertIn("weekly 31%", text)
        self.assertNotIn("5h 31%", text)

    def test_codex_footer_hydrates_status_from_session_file(self):
        s, _ = sink()
        s.session = "session-1"
        b = backends.get("codex")
        with tempfile.TemporaryDirectory() as home:
            base = os.path.join(home, ".codex", "sessions", "2026")
            os.makedirs(base)
            path = os.path.join(base, "rollout-session-1.jsonl")
            rows = [
                {"type": "turn_context",
                 "payload": {"model": "gpt-file", "effort": "xhigh"}},
                {"type": "event_msg", "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 136000},
                        "model_context_window": 272000,
                    },
                    "rate_limits": {
                        "primary": {"used_percent": 7, "window_minutes": 300,
                                    "resets_at": 4102444800},
                        "secondary": {"used_percent": 28, "window_minutes": 10080,
                                      "resets_at": 4102444800},
                    },
                }},
            ]
            with open(path, "w", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row) + "\n")
            with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
                text = "\n".join(b.footer(s, ChatState(cwd="/repo"), cfg()))

        self.assertIn("model: gpt-file", text)
        self.assertIn("effort: xhigh", text)
        self.assertIn("context: 136.0k / 272.0k (50%)", text)
        self.assertIn("5h 7%", text)
        self.assertIn("weekly 28%", text)

    def test_bash_command_rendered_as_code_block(self):
        s, lines = sink()
        backends.get("claude").handle_event({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "git status -s"}}]}}, s)
        self.assertTrue(any("```sh" in l and "git status -s" in l for l in lines))

    def test_streamed_text_accumulates_into_partial(self):
        s, _ = sink()
        b = backends.get("cursor")
        b.handle_event({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "hello "}]}}, s)
        b.handle_event({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "world"}]}}, s)
        self.assertEqual(s.partial, "hello world")

    def test_last_output_missing_session_is_empty(self):
        for name in ("claude", "cursor", "codex"):
            self.assertEqual(backends.get(name).last_output("/no/such/dir", "nope"), "")

    def test_cursor_shell_tool_call_shown_as_code_block(self):
        s, lines = sink()
        backends.get("cursor").handle_event(
            {"type": "tool_call", "subtype": "started",
             "tool_call": {"shellToolCall": {"args": {"command": "git diff",
                                                      "timeout": 30000}}}}, s)
        self.assertTrue(any("```sh" in l and "git diff" in l for l in lines))

    def test_cursor_tool_call_nonzero_exit_surfaced(self):
        s, lines = sink()
        b = backends.get("cursor")
        b.handle_event({"type": "tool_call", "subtype": "completed",
                        "tool_call": {"shellToolCall": {"args": {"command": "false"},
                                      "result": {"failure": {"exitCode": 2,
                                                             "stderr": "boom"}}}}}, s)
        self.assertTrue(any("exit 2" in l and "boom" in l for l in lines))

    def test_cursor_successful_command_completion_is_quiet(self):
        s, lines = sink()
        b = backends.get("cursor")
        b.handle_event({"type": "tool_call", "subtype": "completed",
                        "tool_call": {"shellToolCall": {"args": {"command": "true"},
                                      "result": {"success": {"exitCode": 0,
                                                             "stdout": "ok"}}}}}, s)
        self.assertEqual(lines, [])          # no spam on success

class LimitDetectionTests(unittest.TestCase):
    def test_is_limit_text_markers(self):
        self.assertTrue(backends.is_limit_text("ActionRequiredError: You've hit your usage limit"))
        self.assertTrue(backends.is_limit_text("", "Claude usage limit reached; resets at 7pm"))
        self.assertFalse(backends.is_limit_text("all good", "here is the final answer"))


class RegistryTests(unittest.TestCase):
    def test_an_unknown_agent_falls_back_to_claude_and_says_so_once(self):
        name = "claude-typo-" + str(id(self))
        with self.assertLogs("agentbot.backends", "WARNING") as logged:
            self.assertIs(backends.get(name), backends.REGISTRY["claude"])
            self.assertIs(backends.get(name), backends.REGISTRY["claude"])
        self.assertEqual(len(logged.output), 1)
        self.assertIn(name, logged.output[0])
        self.assertIs(backends.get("codex"), backends.REGISTRY["codex"])

if __name__ == "__main__":
    unittest.main()


class FreeEditionBackendTests(unittest.TestCase):
    """Model lists, session history and usage are Pro: the code is not in the core."""

    def test_pro_only_helpers_are_absent_from_core_backends(self):
        for name, attrs in (
            ("ClaudeBackend", ("fetch_usage", "_preview", "_last_ts")),
            ("CursorBackend", ("usage", "_parse_models", "_cli_sessions", "_token")),
            ("CodexBackend", ("_session_preview", "_is_subagent_meta")),
        ):
            cls = getattr(backends, name)
            for attr in attrs:
                self.assertNotIn(attr, vars(cls), f"{name}.{attr} belongs to Pro")
        for helper in ("_claude_token", "_last_turn", "_msg_text", "_cursor_text"):
            self.assertFalse(hasattr(backends, helper), helper)

    def test_free_defaults(self):
        for b in backends.REGISTRY.values():
            self.assertEqual(b.list_models(cfg()), [])
            self.assertEqual(b.list_sessions("/tmp"), [])
            self.assertEqual(b.limit_reset_epoch(cfg()), 0.0)
            self.assertEqual(b.usage_report(), "")


class CursorFooterTests(unittest.TestCase):
    def test_turn_tokens_are_not_shown_as_a_percentage_of_the_window(self):
        b, (s, _) = backends.get("cursor"), sink()
        b.handle_event({"type": "system", "subtype": "init", "model": "gpt-5.6-sol",
                        "effort": "medium", "fast": True}, s)
        s.last_usage = {"input_tokens": 1418300}       # the sum of every call of the turn
        s.context_window = 272000
        with mock.patch.object(type(b), "usage_report", return_value=""), \
                mock.patch.object(type(b), "usage_line", return_value=""):
            foot = b.footer(s, ChatState(cwd="/repo"), cfg())
        self.assertEqual(foot[0], "🧠 model: gpt-5.6-sol · effort: medium · fast")
        self.assertEqual(foot[1], "📚 tokens this turn: 1418.3k · window 272.0k")
        self.assertNotIn("%", foot[1])

    def test_the_effort_of_a_fast_variant_is_read_from_its_id(self):
        b, st = backends.get("cursor"), ChatState(cwd="/repo")
        self.assertEqual(b.effort_label(cfg(), st, "grok-4.7-low-fast"), "low")

