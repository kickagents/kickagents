"""End-to-end: a fake agent subprocess streams stream-json events through the
real runner + real ClaudeBackend into a fake Telegram transport. Asserts the
final answer is delivered and the session id is returned - the full pipeline,
no network/subprocess."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, backends  # noqa: E402
from agentbot.config import Config  # noqa: E402
from agentbot.state import ChatState  # noqa: E402


def cfg():
    return Config(
        bot_token="x", allowed_ids={1}, start_dir="/tmp", home_dir="/tmp",
        default_backend="", permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=0.0,
        tg_style="", log_path="/tmp/x.log", claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex",
        api="https://api/", restrict_to_project=False,   # e2e: no project boundary
    )


class FakePopen:
    def __init__(self, lines, *a, **k):
        self.stdout = iter(lines)
        self.stderr = iter([])
        self.pid = 424242

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, chat_id, text):
        self.sent.append(text)


CLAUDE_STREAM = [
    '{"type":"system","subtype":"init","session_id":"sess-1"}',
    '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":{"file_path":"/a.py"}}]}}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"working..."}]}}',
    '{"type":"result","result":"**Done.** Here is the final answer.","session_id":"sess-1"}',
]

CURSOR_STREAM = [
    '{"type":"system","subtype":"init","session_id":"cursor-1","model":"composer"}',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Cursor done."}]}}',
    '{"type":"result","result":"Cursor done.","session_id":"cursor-1"}',
]

CODEX_STREAM = [
    '{"type":"thread.started","thread_id":"codex-1"}',
    '{"type":"turn_context","payload":{"model":"gpt-test","effort":"high"}}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"Codex done."}}',
    '{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}',
]


class E2ETests(unittest.TestCase):
    def test_claude_prompt_delivers_answer(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("claude")
        with mock.patch.object(agent.subprocess, "Popen",
                               lambda *a, **k: FakePopen(list(CLAUDE_STREAM))):
            session, err = agent.run_stream(tg, cfg(), b, "do it", "/repo", None, 111, st)
        self.assertIsNone(err)
        self.assertEqual(session, "sess-1")
        joined = "\n".join(tg.sent)
        self.assertIn("Done.", joined)               # final answer delivered
        self.assertIn("Here is the final answer.", joined)

    def test_cursor_prompt_delivers_answer_and_status(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("cursor")
        with mock.patch.object(agent.subprocess, "Popen",
                               lambda *a, **k: FakePopen(list(CURSOR_STREAM))):
            session, err = agent.run_stream(tg, cfg(), b, "do it", "/repo", None, 111, st)

        self.assertIsNone(err)
        self.assertEqual(session, "cursor-1")
        joined = "\n".join(tg.sent)
        self.assertIn("Cursor done.", joined)
        self.assertIn("model: composer", joined)
        self.assertIn("effort: managed by Cursor", joined)

    def test_codex_prompt_delivers_answer_and_status(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("codex")
        with mock.patch.object(agent.subprocess, "Popen",
                               lambda *a, **k: FakePopen(list(CODEX_STREAM))), \
             mock.patch.object(type(b), "_session_file", return_value=""):
            session, err = agent.run_stream(tg, cfg(), b, "do it", "/repo", None, 111, st)

        self.assertIsNone(err)
        self.assertEqual(session, "codex-1")
        joined = "\n".join(tg.sent)
        self.assertIn("Codex done.", joined)
        self.assertIn("model: gpt-test", joined)
        self.assertIn("effort: high", joined)

    def test_missing_cli_reports_error_after_retry(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("codex")
        calls = {"n": 0}
        def boom(*a, **k):
            calls["n"] += 1
            raise FileNotFoundError()
        with mock.patch.object(agent.subprocess, "Popen", boom), \
             mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0):
            session, err = agent.run_stream(tg, cfg(), b, "x", "/repo", None, 111, st)
        self.assertEqual(calls["n"], 2)             # retried once before giving up
        self.assertIsNotNone(err)
        self.assertIn("not found", err)

    def test_transient_missing_cli_retries_then_runs(self):
        # the CLI vanished for a moment (auto-update swap) then reappeared
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("claude")
        calls = {"n": 0}
        def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FileNotFoundError()
            return FakePopen(list(CLAUDE_STREAM))
        with mock.patch.object(agent.subprocess, "Popen", flaky), \
             mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0):
            session, err = agent.run_stream(tg, cfg(), b, "do it", "/repo", None, 111, st)
        self.assertEqual(calls["n"], 2)             # failed once, succeeded on retry
        self.assertIsNone(err)
        self.assertEqual(session, "sess-1")
        self.assertIn("Done.", "\n".join(tg.sent))

    def test_no_final_answer_reports_interrupted(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("claude")
        stream = ['{"type":"system","session_id":"s2"}']  # no result event
        with mock.patch.object(agent.subprocess, "Popen",
                               lambda *a, **k: FakePopen(list(stream))):
            session, err = agent.run_stream(tg, cfg(), b, "x", "/repo", None, 111, st)
        self.assertIsNotNone(err)
        self.assertIn("no final answer", err)

    def test_usage_limit_sets_flag_and_reset(self):
        tg = FakeTelegram()
        st = ChatState(cwd="/repo")
        b = backends.get("claude")
        stream = ['{"type":"system","session_id":"s"}',
                  '{"type":"result","result":"Claude usage limit reached. '
                  'Your limit will reset at 7pm.","session_id":"s"}']
        with mock.patch.object(agent.subprocess, "Popen",
                               lambda *a, **k: FakePopen(list(stream))), \
             mock.patch.object(type(b), "limit_reset_epoch", lambda self, cfg: 4102444800.0):
            agent.run_stream(tg, cfg(), b, "x", "/repo", None, 111, st)
        self.assertTrue(st.limit_hit)
        self.assertEqual(st.limit_reset_epoch, 4102444800.0)


if __name__ == "__main__":
    unittest.main()
