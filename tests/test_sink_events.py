"""Structured run events (`Sink.observe` / `Sink.event`): what an add-on such as a phone UI
sees of a turn, next to the Telegram stream. The real runner and backends, a fake Popen."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_e2e import CLAUDE_STREAM, CODEX_STREAM, FakePopen, FakeTelegram, cfg

from agentbot import agent, backends
from agentbot.backends import base
from agentbot.state import ChatState


class ObservedRunner(agent.Runner):
    """What an add-on does: subscribe in its runner subclass."""
    seen = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sink.observe(lambda kind, data: ObservedRunner.seen.append((kind, data)))


def run(stream, backend):
    ObservedRunner.seen = []
    with mock.patch.object(agent.subprocess, "Popen", lambda *a, **k: FakePopen(list(stream))):
        result = agent.run_stream(FakeTelegram(), cfg(), backends.get(backend), "do it", "/repo",
                                  None, 111, ChatState(cwd="/repo"), runner_cls=ObservedRunner)
    return result, ObservedRunner.seen


class SinkEventTests(unittest.TestCase):
    def test_claude_turn_reports_start_tool_lines_and_end(self):
        (session, err), seen = run(CLAUDE_STREAM, "claude")
        kinds = [k for k, _ in seen]
        self.assertEqual(kinds[0], "start")
        self.assertEqual(kinds[-1], "end")
        self.assertEqual(seen[0][1], {"backend": "claude", "cwd": "/repo", "prompt": "do it"})
        tool = next(d for k, d in seen if k == "tool")
        self.assertEqual(tool, {"name": "Read", "input": {"file_path": "/a.py"}})
        lines = [d["text"] for k, d in seen if k == "line"]
        self.assertIn("working...", lines)
        end = seen[-1][1]
        self.assertEqual(end["session"], "sess-1")
        self.assertIsNone(end["error"])
        self.assertIn("final answer", end["answer"])
        self.assertFalse(end["cancelled"])
        self.assertEqual((session, err), ("sess-1", None))

    def test_codex_command_is_a_tool_event(self):
        stream = ['{"type":"thread.started","thread_id":"codex-1"}',
                  '{"type":"item.started","item":{"type":"command_execution","command":"ls -la"}}',
                  ('{"type":"item.completed","item":{"type":"command_execution","command":"ls -la",'
                  '"exit_code":2,"aggregated_output":"no such dir"}}')] + CODEX_STREAM[2:]
        _, seen = run(stream, "codex")
        self.assertIn(("tool", {"name": "Bash", "input": {"command": "ls -la"}}), seen)
        result = next(d for k, d in seen if k == "tool_result")
        self.assertFalse(result["ok"])
        self.assertTrue(result["text"].startswith("exit 2"))

    def test_cursor_tool_call_started_and_failed(self):
        sink = backends.Sink(lambda line: None)
        seen = []
        sink.observe(lambda kind, data: seen.append((kind, data)))
        cursor = backends.get("cursor")
        args = {"command": "npm test"}
        cursor.handle_event({"type": "tool_call", "subtype": "started",
                             "tool_call": {"shellToolCall": {"args": args}}}, sink)
        cursor.handle_event({"type": "tool_call", "subtype": "completed", "tool_call": {
            "shellToolCall": {"args": args, "result": {"failure": {"exitCode": 1}}}}}, sink)
        self.assertEqual(seen[0], ("tool", {"name": "Bash", "input": args}))
        self.assertEqual(seen[1], ("tool_result", {"ok": False, "text": "exit 1"}))

    def test_a_failing_observer_is_logged_and_the_run_goes_on(self):
        sink = backends.Sink(lambda line: None)
        calls = []

        def broken(kind, data):
            raise RuntimeError("observer bug")
        sink.observe(broken)
        sink.observe(lambda kind, data: calls.append(kind))
        with self.assertLogs("agentbot.backends.base", "WARNING"):
            sink.event("line", text="x")
        self.assertEqual(calls, ["line"])

    def test_no_observers_is_the_free_edition_default(self):
        sink = backends.Sink(lambda line: None)
        self.assertEqual(sink.observers, [])
        sink.event("line", text="nothing listens")          # no error
        self.assertEqual(set(base.EVENT_KINDS), {"start", "line", "tool", "tool_result", "end"})

    def test_end_is_reported_when_the_run_raises(self):
        ObservedRunner.seen = []
        r = ObservedRunner(FakeTelegram(), cfg(), backends.get("claude"), "p", "/repo", "s0",
                           1, ChatState(cwd="/repo"))
        with mock.patch.object(agent.Runner, "_run", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                r.run()
        self.assertEqual(ObservedRunner.seen[-1][0], "end")
        self.assertEqual(ObservedRunner.seen[-1][1]["session"], "s0")
        self.assertTrue(ObservedRunner.seen[-1][1]["error"])


if __name__ == "__main__":
    unittest.main()
