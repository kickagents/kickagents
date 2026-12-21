import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, backends
from agentbot.config import Config
from agentbot.state import ChatState

# a folder that exists on every OS ("/tmp" is not one on Windows)
TMP = "/tmp" if os.name != "nt" else tempfile.gettempdir()


def cfg():
    return Config(
        bot_token="x", allowed_ids={1}, start_dir=TMP, home_dir=TMP,
        default_backend="", permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=3.0,
        tg_style="", log_path=os.path.join(TMP, "x.log"), claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex",
        api="https://api/",
    )


class FakeTG:
    def __init__(self):
        self.sent = []

    def send(self, chat_id, text):
        self.sent.append(text)


# Emits the terminal result, then keeps stdout open (models an agent that spawned
# a background process which inherits and holds the pipe). The old runner blocked
# here waiting for EOF; the fix must break on the result and return promptly.
BG_SCRIPT = (
    "import sys, time\n"
    "sys.stdout.write('{\"type\": \"result\", \"result\": \"done\"}\\n')\n"
    "sys.stdout.flush()\n"
    "time.sleep(30)\n"
)


class BgHolderBackend(backends.Backend):
    name = "fake"

    def build_argv(self, cfg, prompt, cwd, session, st):
        return [sys.executable, "-c", BG_SCRIPT]

    def handle_event(self, o, sink):
        if o.get("type") == "result":
            sink.result = o
            sink.answer = (o.get("result") or "").strip()


class StaleFlushTests(unittest.TestCase):
    """A line printed right after a flush used to wait for the next event; the watchdog
    now sends it once it is older than the flush interval."""

    def _runner(self, flush_sec):
        c = cfg()
        c.stream_flush_sec = flush_sec
        return agent.Runner(FakeTG(), c, backends.get("claude"), "p", TMP, None, 1,
                            ChatState(cwd=TMP))

    def test_fresh_line_is_buffered_then_sent_once_stale(self):
        r = self._runner(0.2)
        r.emit("about to run a long build")      # within the interval: stays buffered
        self.assertEqual(r.tg.sent, [])
        r.flush_stale()
        self.assertEqual(r.tg.sent, [])           # not stale yet
        time.sleep(0.25)
        r.flush_stale()
        self.assertEqual(r.tg.sent, ["about to run a long build"])
        r.flush_stale()                           # nothing left: no duplicate send
        self.assertEqual(len(r.tg.sent), 1)

    def test_watchdog_flushes_stale_line_while_the_agent_is_silent(self):
        r = self._runner(0.2)

        class Quiet:                               # a process that is still running
            pid = 0
            def poll(self):
                return None
        r.p = Quiet()
        import threading
        t = threading.Thread(target=r.watch, daemon=True)
        t.start()
        r.emit("starting the test suite")
        deadline = time.monotonic() + 3
        while not r.tg.sent and time.monotonic() < deadline:
            time.sleep(0.05)
        r.stop_watch.set()
        t.join(2)
        self.assertEqual(r.tg.sent, ["starting the test suite"])


class ButtonTokenTests(unittest.TestCase):
    """Stop and "Allow and continue" buttons carry random tokens, not the chat generation
    (it restarts at 0 with the bot and stays the same across runs in one context)."""

    class MarkupTG(FakeTG):
        def __init__(self):
            super().__init__()
            self.markups = []

        def send_markup(self, chat_id, text, markup):
            self.markups.append(markup)

    def test_each_run_gets_its_own_stop_token(self):
        st = ChatState(cwd=TMP)
        r1 = agent.Runner(FakeTG(), cfg(), backends.get("claude"), "p", TMP, None, 1, st)
        first = st.run_token
        r2 = agent.Runner(FakeTG(), cfg(), backends.get("claude"), "p", TMP, None, 1, st)
        self.assertRegex(first, r"^[0-9a-f]{12}$")
        self.assertNotEqual(first, st.run_token)
        self.assertEqual((r1.stop_token, r2.stop_token), (first, st.run_token))

    def test_each_offer_gets_its_own_key(self):
        st = ChatState(cwd=TMP, gen=3)
        tg = self.MarkupTG()
        r = agent.Runner(tg, cfg(), backends.get("codex"), "p", TMP, None, 1, st)
        r.offer_blocked(["rm -rf build"])
        first = st.blocked_key
        r.offer_blocked(["rm -rf dist"])
        self.assertRegex(first, r"^3\.[0-9a-f]{12}$")
        self.assertNotEqual(first, st.blocked_key)
        data = [b["callback_data"] for b in tg.markups[-1]["inline_keyboard"][0]]
        self.assertEqual(data, [f"ab:{st.blocked_key}:y", f"ab:{st.blocked_key}:n"])
        self.assertLess(len(data[0].encode()), 64)


class BackgroundDoesNotBlockTests(unittest.TestCase):
    def test_result_delivered_without_waiting_for_lingering_child(self):
        tg = FakeTG()
        st = ChatState(cwd=TMP)
        t0 = time.monotonic()
        _sid, err = agent.run_stream(tg, cfg(), BgHolderBackend(),
                                     "hi", TMP, None, 1, st)
        elapsed = time.monotonic() - t0

        self.assertIsNone(err)
        self.assertIn("done", tg.sent)                       # answer was delivered
        self.assertLess(elapsed, 15, "must not block on the 30s background child")
        self.assertTrue(any("background task" in s for s in tg.sent))


# A good event, two odd ones (a backend bug on one, a stray JSON list), then the result.
ODD_SCRIPT = (
    "import json, sys\n"
    "for o in ({'type': 'text', 'text': 'working'}, {'type': 'boom'}, [1, 2],\n"
    "          {'type': 'boom'}, {'type': 'boom'},\n"
    "          {'type': 'result', 'result': 'final answer'}):\n"
    "    sys.stdout.write(json.dumps(o) + '\\n')\n"
)


class OddEventBackend(backends.Backend):
    name = "fake"

    def build_argv(self, cfg, prompt, cwd, session, st):
        return [sys.executable, "-c", ODD_SCRIPT]

    def handle_event(self, o, sink):
        if o["type"] == "boom":
            raise AttributeError("'str' object has no attribute 'get'")   # a format change
        if o["type"] == "text":
            sink.emit(o["text"])
        elif o["type"] == "result":
            sink.result = o
            sink.answer = o["result"]


class OddEventTests(unittest.TestCase):
    def test_one_bad_event_does_not_end_the_turn(self):
        tg = FakeTG()
        with self.assertLogs("agentbot.agent", "WARNING") as logged:
            _sid, err = agent.run_stream(tg, cfg(), OddEventBackend(), "hi", TMP, None, 1,
                                         ChatState(cwd=TMP))
        self.assertIsNone(err)
        self.assertIn("final answer", "\n".join(tg.sent))
        self.assertFalse(any("interrupted" in s for s in tg.sent))
        self.assertIn("bad fake event skipped", logged.output[0])
        self.assertIn("AttributeError", logged.output[0])
        # three bad events: one traceback, then a count, not three tracebacks
        self.assertEqual(sum("Traceback" in line for line in logged.output), 1)
        self.assertIn("3 fake events of this run could not be read", logged.output[-1])


# Streams an intro line, a tool line, a final line, then a result that echoes the
# intro+final concatenated (as Cursor really does). Text must appear in place -
# intro before the tool, final after - and the echoed result must NOT be re-sent.
INTERLEAVE_SCRIPT = (
    "import sys\n"
    "for line in ["
    "'{\"type\": \"text\", \"text\": \"Intro sentence.\"}',"
    "'{\"type\": \"tool\"}',"
    "'{\"type\": \"text\", \"text\": \"Final answer.\"}',"
    "'{\"type\": \"result\", \"result\": \"Intro sentence.Final answer.\"}']:\n"
    "    sys.stdout.write(line + '\\n'); sys.stdout.flush()\n"
)


class InterleaveBackend(backends.Backend):
    name = "fake"

    def build_argv(self, cfg, prompt, cwd, session, st):
        return [sys.executable, "-c", INTERLEAVE_SCRIPT]

    def handle_event(self, o, sink):
        t = o.get("type")
        if t == "text":
            sink.emit(o["text"])
            sink.partial += o["text"]
        elif t == "tool":
            sink.emit("🔧 TOOL")
        elif t == "result":
            sink.result = o
            sink.answer = (o.get("result") or "").strip()


class LiveStreamingTests(unittest.TestCase):
    def test_text_streams_in_place_and_result_not_duplicated(self):
        tg = FakeTG()
        st = ChatState(cwd=TMP)
        _sid, err = agent.run_stream(tg, cfg(), InterleaveBackend(),
                                     "hi", TMP, None, 1, st)
        self.assertIsNone(err)
        joined = "\n".join(tg.sent)
        # order: intro, then the tool, then final
        i_intro = joined.index("Intro sentence.")
        i_tool = joined.index("TOOL")
        i_final = joined.index("Final answer.")
        self.assertLess(i_intro, i_tool)
        self.assertLess(i_tool, i_final)
        # the result echoed intro+final but must not be re-sent -> each appears once
        self.assertEqual(joined.count("Final answer."), 1)
        self.assertEqual(joined.count("Intro sentence."), 1)


# Claude-format streams emitted by a fake CLI, exercising the real ClaudeBackend
# background-task parsing end-to-end through run_stream.
_BG_COMPLETE = r'''
import sys, time, json
def w(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
w({"type":"system","subtype":"task_started","task_id":"t1","description":"sleep job"})
w({"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"t1","description":"sleep job"}]})
w({"type":"assistant","message":{"content":[{"type":"text","text":"Started in background."}]}})
w({"type":"result","result":"Started in background."})
time.sleep(1)
w({"type":"system","subtype":"background_tasks_changed","tasks":[]})
w({"type":"system","subtype":"task_notification","task_id":"t1","status":"completed","summary":"Background command completed (exit code 0)"})
w({"type":"assistant","message":{"content":[{"type":"text","text":"The task finished."}]}})
w({"type":"result","result":"The task finished."})
'''

_BG_SERVER = r'''
import sys, time, json
def w(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
w({"type":"system","subtype":"task_started","task_id":"t1","description":"web server"})
w({"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"t1","description":"web server"}]})
w({"type":"assistant","message":{"content":[{"type":"text","text":"Started server in background."}]}})
w({"type":"result","result":"Started server in background."})
time.sleep(8)
'''


_BG_SHORT_SERVER = _BG_SERVER.replace("time.sleep(8)", "time.sleep(3)")


class ClaudeBgBackend(backends.ClaudeBackend):
    def __init__(self, script):
        super().__init__()
        self._script = script

    def build_argv(self, cfg, prompt, cwd, session, st):
        return [sys.executable, "-c", self._script]

    def footer(self, sink, st, cfg):
        return []                       # avoid the network usage fetch in tests


class BackgroundTaskTests(unittest.TestCase):
    def test_callback_streams_within_turn_not_cut_off(self):
        tg = FakeTG()
        st = ChatState(cwd=TMP)
        _sid, err = agent.run_stream(tg, cfg(), ClaudeBgBackend(_BG_COMPLETE),
                                     "go", TMP, None, 1, st)
        self.assertIsNone(err)
        joined = "\n".join(tg.sent)
        self.assertIn("Started in background.", joined)      # first result
        self.assertIn("🔔", joined)                          # completion callback
        self.assertIn("The task finished.", joined)          # follow-up turn after it
        self.assertIsNone(st.bg)                             # completed, not detached
        self.assertLess(joined.index("Started in background."), joined.index("🔔"))
        self.assertLess(joined.index("🔔"), joined.index("The task finished."))

    def test_free_edition_waits_for_background_task_and_never_detaches(self):
        tg = FakeTG()
        st = ChatState(cwd=TMP)
        t0 = time.monotonic()
        _sid, err = agent.run_stream(tg, cfg(), ClaudeBgBackend(_BG_SHORT_SERVER),
                                     "go", TMP, None, 1, st)
        elapsed = time.monotonic() - t0
        self.assertIsNone(err)
        self.assertGreaterEqual(elapsed, 2.5, "free edition waits for the task to end")
        self.assertIsNone(st.bg)                             # nothing left detached
        self.assertFalse(any("Still running in the background" in s for s in tg.sent))


if __name__ == "__main__":
    unittest.main()


class CardTG(FakeTG):
    """A transport with progress cards: records which cards still carry a button."""

    def __init__(self):
        super().__init__()
        self.cards = {}                       # message id -> (text, markup)
        self.text_transforms = []

    def backing_off(self):
        return False

    def send(self, chat_id, text, silent=False, into=None):
        self.sent.append(text)
        return False

    def send_card(self, chat_id, text, markup=None, html=False, silent=True):
        mid = len(self.cards) + 1
        self.cards[mid] = (text, markup)
        return mid

    def edit_message(self, chat_id, message_id, text, markup=None, html=False):
        self.cards[message_id] = (text, markup)
        return True


class NoStartBackend(backends.Backend):
    name = "fake"

    def __init__(self, argv):
        self.argv = argv

    def build_argv(self, cfg, prompt, cwd, session, st):
        return list(self.argv)

    def handle_event(self, o, sink):
        pass


QUICK_SCRIPT = ("import sys\n"
                "sys.stdout.write('{\"type\": \"result\", \"result\": \"done\"}\\n')\n")


class RunJournalTests(unittest.TestCase):
    """The restart journal learns the live card and the agent's pid while the run goes on,
    so a restart can name the run and remove its dead Stop button."""

    def test_card_and_pid_reach_the_journal(self):
        tg, st, notes = CardTG(), ChatState(cwd=TMP), []
        st.journal = lambda **kw: notes.append(kw)
        b = NoStartBackend([sys.executable, "-c", QUICK_SCRIPT])
        b.handle_event = lambda o, sink: (setattr(sink, "result", o),
                                          setattr(sink, "answer", o.get("result")))
        _sid, err = agent.run_stream(tg, cfg(), b, "hi", TMP, None, 1, st)
        self.assertIsNone(err)
        self.assertEqual(notes[0], {"card": 1})            # sent before the CLI starts
        self.assertIsInstance(notes[1]["pid"], int)

    def test_a_failing_journal_never_fails_the_run(self):
        tg, st = CardTG(), ChatState(cwd=TMP)

        def broken(**kw):
            raise RuntimeError("disk gone")
        st.journal = broken
        b = NoStartBackend([sys.executable, "-c", QUICK_SCRIPT])
        b.handle_event = lambda o, sink: (setattr(sink, "result", o),
                                          setattr(sink, "answer", o.get("result")))
        with mock.patch("sys.stderr"):
            _sid, err = agent.run_stream(tg, cfg(), b, "hi", TMP, None, 1, st)
        self.assertIsNone(err)

    def test_no_journal_is_fine(self):
        r = agent.Runner(CardTG(), cfg(), backends.get("claude"), "p", TMP, None, 1,
                         ChatState(cwd=TMP))
        r.journal(pid=5)                                   # st.journal is None: nothing


class CliCannotStartTests(unittest.TestCase):
    """N2: a CLI that never starts ends the card with the error and no Stop button."""

    def run_once(self, popen_error=None, argv=("no-such-agent-cli-xyz",)):
        tg = CardTG()
        b = NoStartBackend(list(argv))
        st = ChatState(cwd=TMP)
        patches = [mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0)]
        if popen_error is not None:
            patches.append(mock.patch.object(agent.subprocess, "Popen",
                                             side_effect=popen_error))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        _sid, err = agent.run_stream(tg, cfg(), b, "hi", TMP, None, 1, st)
        self.assertTrue(tg.cards)
        for text, markup in tg.cards.values():
            self.assertIsNone(markup, text)              # no Stop button left
            self.assertNotIn("starting", text)
            self.assertIn("Ended with an error", text)
        return err

    def test_cli_not_found(self):
        with mock.patch.object(agent, "fit_command_line",
                               side_effect=lambda b, argv, p: (argv, None, None)):
            err = self.run_once(popen_error=FileNotFoundError(2, "No such file"))
        self.assertIn("CLI not found", err)
        self.assertIn("TG_AGENT_FAKE_BIN", err)

    def test_other_os_error(self):
        with mock.patch.object(agent, "fit_command_line",
                               side_effect=lambda b, argv, p: (argv, None, None)):
            err = self.run_once(popen_error=PermissionError(13, "Permission denied"))
        self.assertIn("Couldn't start the 'fake' CLI", err)
        self.assertIn("Permission denied", err)
        self.assertIn("TG_AGENT_FAKE_BIN", err)

    def test_windows_batch_refusal(self):
        with mock.patch.object(agent, "fit_command_line",
                               side_effect=ValueError("a .cmd file is not run")):
            err = self.run_once()
        self.assertIn("a .cmd file is not run", err)

    def test_an_unexpected_error_still_ends_the_card(self):
        tg = CardTG()
        with mock.patch.object(agent, "fit_command_line",
                               side_effect=lambda b, argv, p: (argv, None, None)), \
                mock.patch.object(agent.subprocess, "Popen", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                agent.run_stream(tg, cfg(), NoStartBackend(["x"]), "hi", TMP, None, 1,
                                 ChatState(cwd=TMP))
        self.assertTrue(all(m is None for _t, m in tg.cards.values()))
