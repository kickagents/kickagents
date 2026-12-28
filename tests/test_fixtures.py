"""Replay real agent CLI streams (recorded by tests/fixtures/record.py) through the real
backends. Hand-written fake streams drift from what the CLIs really print; these do not.
When a CLI update changes its output, re-record and these tests show what broke."""

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import backends, progress, render  # noqa: E402
from agentbot.backends import Sink  # noqa: E402
from agentbot.backends.base import is_auth_error  # noqa: E402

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


    @unittest.skipUnless(have("cursor-partial"), "not recorded")
    def test_partial_output_is_not_doubled(self):
        """CORE-E2E-24: with --stream-partial-output Cursor sends every delta, then the
        whole text once more; the chat and the answer get it once."""
        sink, lines = replay("cursor", "cursor-partial")
        full = sink.answer
        self.assertTrue(full)
        self.assertEqual(sink.partial.strip(), full)
        self.assertEqual("".join(lines).count(full), 1, lines)

    def test_partial_output_then_a_tool_then_new_words(self):
        """CORE-E2E-24: a new message after a tool call is never taken for the copy."""
        lines = []
        sink = Sink(lines.append)
        backend = backends.get("cursor")
        for event in [
                {"type": "assistant", "timestamp_ms": 1, "message": {"content": [{"type": "text", "text": "Look"}]}},
                {"type": "assistant", "timestamp_ms": 2, "message": {"content": [{"type": "text", "text": "ing."}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}]}},
                {"type": "result", "subtype": "success", "result": "Looking.Looking."}]:
            backend.handle_event(event, sink)
        self.assertEqual(lines, ["Look", "ing.", "Looking."])


    def run_events(self, events):
        lines = []
        sink = Sink(lines.append)
        backend = backends.get("cursor")
        for event in events:
            backend.handle_event(event, sink)
        return lines

    def test_whitespace_deltas_still_match_the_repeated_text(self):
        def d(text, ts):
            return {"type": "assistant", "timestamp_ms": ts, "message": {"content": [{"type": "text", "text": text}]}}
        lines = self.run_events([d("Para one.", 1), d("\n\n", 2), d("Para two.", 3),
                                 {"type": "assistant", "message": {"content": [
                                     {"type": "text", "text": "Para one.\n\nPara two."}]}}])
        self.assertEqual(lines, ["Para one.", "Para two."])

    def test_a_tool_call_event_ends_the_segment(self):
        def d(text, ts):
            return {"type": "assistant", "timestamp_ms": ts, "message": {"content": [{"type": "text", "text": text}]}}
        lines = self.run_events([
            d("Look", 1),
            {"type": "tool_call", "subtype": "started", "tool_call": {"readToolCall": {"args": {"path": "a"}}}},
            d("Done", 2),
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "LookDone"}]}}])
        self.assertIn("LookDone", lines, "a copy spanning a tool call must not be swallowed")


class CodexFixtures(unittest.TestCase):
    @unittest.skipUnless(have("codex-unauthorized"), "not recorded")
    def test_logged_out_codex_is_an_auth_error(self):
        """A real `codex exec --json` stream (CORE-E2E-25): logged out, it retries, then
        the turn fails with HTTP 401, which the bot must read as "not logged in"."""
        sink, _ = replay("codex", "codex-unauthorized")
        self.assertTrue(sink.session)
        self.assertFalse(sink.result)
        self.assertIn("401", sink.err or "")
        self.assertTrue(is_auth_error(sink.err))


class StreamShape(unittest.TestCase):
    def test_drift_fails_on_new_and_vanished_required_types(self):
        """CORE-E2E-25: what `record.py --check` (nightly) fails on."""
        old = ["assistant", "result/success", "system/init", "thinking/delta"]
        self.assertEqual(record.drift("cursor", old, old), ([], []))
        failures, notes = record.drift("cursor", old, ["assistant", "result/success",
                                                       "system/init", "reasoning/delta"])
        self.assertEqual(failures, ["new event type 'reasoning/delta'"])
        self.assertEqual(notes, ["optional event type 'thinking/delta' not seen"])
        failures, _ = record.drift("cursor", old, ["assistant", "system/init", "thinking/delta"])
        self.assertEqual(failures, ["required event type 'result/success' vanished"])

    def test_a_known_ignored_type_is_a_note_not_drift(self):
        old = ["assistant", "result/success", "system/init"]
        failures, notes = record.drift("claude", old, old + ["system/commands_changed"])
        self.assertEqual(failures, [])
        self.assertEqual(notes, ["known ignored event type 'system/commands_changed' seen"])
        failures, _ = record.drift("cursor", old, old + ["system/commands_changed"])
        self.assertEqual(failures, ["new event type 'system/commands_changed'"])

    def test_every_agent_has_a_recorded_stream(self):
        """Codex too: its `--json` vocabulary was renamed before (CORE-E2E-25)."""
        for agent in ("claude", "cursor", "codex"):
            self.assertTrue([n for n in os.listdir(STREAMS) if n.startswith(agent + "-")], agent)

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
                self.assertLessEqual(render.tg_len(html), progress.MAX_CARD_CHARS)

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
