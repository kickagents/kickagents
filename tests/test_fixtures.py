"""Replay real agent CLI streams (recorded by tests/fixtures/record.py) through the real
backends. Hand-written fake streams drift from what the CLIs really print; these do not.
When a CLI update changes its output, re-record and these tests show what broke."""

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import backends, progress  # noqa: E402
from agentbot.backends import Sink  # noqa: E402

STREAMS = os.path.join(ROOT, "tests", "fixtures", "streams")
sys.path.insert(0, os.path.join(ROOT, "tests", "fixtures"))
import record  # noqa: E402


def load(name):
    with open(os.path.join(STREAMS, name + ".jsonl"), encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def replay(agent, name):
    lines = []
    sink = Sink(lines.append)
    backend = backends.get(agent)
    for event in load(name):
        backend.handle_event(event, sink)
    return sink, lines


def have(name):
    return os.path.exists(os.path.join(STREAMS, name + ".jsonl"))


class ClaudeFixtures(unittest.TestCase):
    @unittest.skipUnless(have("claude-answer"), "not recorded")
    def test_plain_answer(self):
        sink, _ = replay("claude", "claude-answer")
        self.assertIn("PONG", sink.answer)
        self.assertTrue(sink.result)
        self.assertTrue(sink.session)
        self.assertTrue(sink.model)

    @unittest.skipUnless(have("claude-tool"), "not recorded")
    def test_tool_call_is_shown_and_the_file_noted(self):
        sink, lines = replay("claude", "claude-tool")
        self.assertTrue([x for x in lines if x.startswith("🔧 Read")], lines)
        self.assertIn("first line of notes", sink.answer)
        self.assertTrue(any(p.endswith("notes.md") for p in sink.touched))

    @unittest.skipUnless(have("claude-permission"), "not recorded")
    def test_permission_flow_ends_with_the_command_run(self):
        sink, lines = replay("claude", "claude-permission")
        self.assertTrue([x for x in lines if "mkdir -p build_probe" in x], lines)
        self.assertIn("made", sink.answer)
        self.assertFalse((sink.result or {}).get("permission_denials"))


class CursorFixtures(unittest.TestCase):
    @unittest.skipUnless(have("cursor-answer"), "not recorded")
    def test_plain_answer(self):
        sink, _ = replay("cursor", "cursor-answer")
        self.assertIn("PONG", sink.answer)
        self.assertTrue(sink.session)

    @unittest.skipUnless(have("cursor-rejected"), "not recorded")
    def test_rejected_shell_command_is_collected_for_the_owner(self):
        sink, lines = replay("cursor", "cursor-rejected")
        self.assertIn("touch probe.txt", sink.blocked)
        self.assertTrue([x for x in lines if x.startswith("⛔ not allowed: touch probe.txt")])
        self.assertTrue(sink.answer)


class StreamShape(unittest.TestCase):
    def test_manifest_matches_the_recordings(self):
        """The manifest is the reviewed shape of each stream; a re-record that changes the
        shape shows up in `git diff tests/fixtures/streams/manifest.json`."""
        with open(os.path.join(STREAMS, "manifest.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        for name, shape in manifest.items():
            if have(name):
                self.assertEqual(record.shape(load(name)), shape, name)

    def test_every_recorded_line_renders_as_a_progress_step(self):
        for name in os.listdir(STREAMS):
            if not name.endswith(".jsonl"):
                continue
            agent = name.split("-")[0]
            _, lines = replay(agent, name[:-6])
            for line in lines:
                if progress.is_agent_text(line):
                    continue
                html = progress.ProgressCard.body([line])
                self.assertTrue(html.strip(), line)
                self.assertLessEqual(len(html), progress.MAX_CARD_CHARS)

    def test_recordings_hold_no_personal_data(self):
        home = os.path.expanduser("~")
        for name in os.listdir(STREAMS):
            with open(os.path.join(STREAMS, name), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn(home, text, name)
            self.assertNotRegex(text, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.(com|org|net|io)", name)
            self.assertNotIn("mcp__claude_ai", text, name)


if __name__ == "__main__":
    unittest.main()
