"""The runner (agentbot/agent.py) when things go wrong: odd stream events, a CLI that cannot
start, dies without an answer, ignores signals or hits the hard timeout, and files that
cannot be attached. A scripted fake `Popen` and a tiny backend replace the agent CLI."""

import io
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, backends, outputs
from agentbot.config import Config
from agentbot.state import ChatState

TMP = tempfile.gettempdir()
DEADLINE = 10


def cfg(**kw):
    c = Config(
        bot_token="x", allowed_ids={1}, start_dir=TMP, home_dir=TMP,
        default_backend="", permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=0.0,
        tg_style="", log_path=os.path.join(TMP, "x.log"), claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex", api="https://api/", restrict_to_project=False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class TG:
    """Messages-mode transport (no cards): every text is one message."""

    def __init__(self):
        self.sent = []

    def send(self, chat_id, text, silent=False, into=None):
        self.sent.append(text)


class ScriptBackend(backends.Backend):
    """`{"t": "text"}` streams words, `{"t": "result"}` ends the turn, `{"t": "err"}` sets
    the CLI error, `{"t": "bad"}` is an event this backend cannot read."""

    name = "fake"

    def build_argv(self, cfg, prompt, cwd, session, st):
        return ["fake-agent", prompt]

    def handle_event(self, o, sink):
        t = o.get("t")
        if t == "bad":
            raise KeyError("unexpected shape")
        if t == "text":
            sink.partial += o["text"]
            sink.emit(o["text"])
        elif t == "err":
            sink.err = o["text"]
        elif t == "result":
            sink.session = "s-1"
            sink.answer = o.get("text", "")
            sink.result = o

    def footer_basic(self, sink, st, cfg):
        return ["footer"]


class FakePopen:
    """A CLI: `lines` come out on stdout, then EOF. With `hold=True` stdout stays open until
    the process is killed (kill_tree is patched to call `killed`)."""

    def __init__(self, lines, stderr="", hold=False, rc=0):
        self.q = queue.Queue()
        for line in lines:
            self.q.put(line + "\n")
        if not hold:
            self.q.put(None)
        self.stdout = iter(self.q.get, None)
        self.stderr = io.StringIO(stderr)
        self.pid, self.rc, self.signals = 4242, None if hold else rc, []

    def killed(self, sig):
        self.signals.append(sig)
        self.rc = -9
        self.q.put(None)

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        return self.rc


class Case(unittest.TestCase):
    def run_turn(self, proc, c=None, st=None, backend=None, popen=None):
        self.tg = TG()
        self.st = st or ChatState(cwd=TMP)
        b = backend or ScriptBackend()
        r = agent.Runner(self.tg, c or cfg(), b, "do it", TMP, None, 1, self.st)
        box = {}
        with mock.patch.object(agent.subprocess, "Popen", popen or (lambda *a, **k: proc)), \
                mock.patch.object(agent, "kill_tree", side_effect=lambda pid, sig: proc.killed(sig)), \
                mock.patch.object(agent.oscompat, "track"):
            t = threading.Thread(target=lambda: box.setdefault("out", r.run()), daemon=True)
            t.start()
            t.join(DEADLINE)
        self.assertFalse(t.is_alive(), "the turn did not end")
        self.runner = r
        return box["out"]


class StreamTests(Case):
    def test_noise_and_unreadable_events_do_not_lose_the_answer(self):
        lines = ["", "not json", "[1, 2]", '"text"', "42", '{"t": "bad"}', '{"t": "bad"}',
                 '{"t": "result", "text": "the answer"}']
        with self.assertLogs(agent.logger, "WARNING") as logs:
            out = self.run_turn(FakePopen(lines))
        self.assertEqual(out, ("s-1", None))
        self.assertIn("the answer", self.tg.sent)
        self.assertEqual(self.runner.bad_events, 2)
        text = "\n".join(logs.output)
        self.assertIn("bad fake event skipped", text)                  # the first, in full
        self.assertIn("2 fake events of this run could not be read", text)

    def test_one_unreadable_event_is_logged_once_without_a_count(self):
        with self.assertLogs(agent.logger, "WARNING") as logs:
            self.run_turn(FakePopen(['{"t": "bad"}', '{"t": "result", "text": "ok"}']))
        self.assertFalse(any("could not be read" in x for x in logs.output))

    def test_a_footer_that_fails_does_not_turn_the_answer_into_an_error(self):
        b = ScriptBackend()
        b.footer_basic = mock.Mock(side_effect=RuntimeError("no usage"))
        with self.assertLogs(agent.logger, "WARNING"):
            out = self.run_turn(FakePopen(['{"t": "result", "text": "fine"}']), backend=b)
        self.assertEqual(out, ("s-1", None))
        self.assertEqual(self.tg.sent, ["fine"])

    def test_an_answer_already_streamed_is_not_sent_again(self):
        self.run_turn(FakePopen(['{"t": "text", "text": "Done here."}',
                                 '{"t": "result", "text": "Done here."}']))
        self.assertEqual(self.tg.sent.count("Done here."), 1)


class NoAnswerTests(Case):
    def test_partial_words_are_salvaged_and_flagged(self):
        out = self.run_turn(FakePopen(['{"t": "text", "text": "half an answer"}']))
        self.assertEqual(out, (None, None))
        self.assertEqual(self.tg.sent, ["half an answer", "⚠️ (turn may be incomplete)"])

    def test_the_cli_error_is_returned(self):
        out = self.run_turn(FakePopen(['{"t": "err", "text": "model overloaded"}']))
        self.assertEqual(out[1], "⚠️ fake error: model overloaded")

    def test_a_login_error_leaves_the_text_to_the_login_notice(self):
        out = self.run_turn(FakePopen(['{"t": "err", "text": "Invalid API key · Please run /login"}']))
        self.assertIsNone(out[1])
        self.assertTrue(self.st.auth_failed)

    def test_silence_returns_the_stderr_tail(self):
        out = self.run_turn(FakePopen([], stderr="x" * 2000 + "Traceback: boom\n"))
        self.assertTrue(out[1].startswith("⚠️ Request interrupted (no final answer).\n"))
        self.assertTrue(out[1].endswith("Traceback: boom\n"))
        self.assertLess(len(out[1]), 900)

    def test_a_cancelled_turn_is_quiet(self):
        st = ChatState(cwd=TMP)
        st.cancelled = True
        out = self.run_turn(FakePopen([], stderr="killed"), st=st)
        self.assertEqual(out, (None, None))
        self.assertEqual(self.tg.sent, [])

    def test_a_cancel_during_start_kills_the_new_process(self):
        st = ChatState(cwd=TMP)
        st.cancelled = True
        proc = FakePopen([], hold=True)
        self.run_turn(proc, st=st)
        self.assertEqual(proc.signals, [agent.oscompat.SIGKILL])

    def test_the_hard_timeout_kills_a_silent_run(self):
        proc = FakePopen(['{"t": "text", "text": "thinking about it"}'], hold=True)
        out = self.run_turn(proc, c=cfg(timeout_sec=0.2))
        self.assertIn(agent.oscompat.SIGKILL, proc.signals)
        self.assertIsNone(out[1])                      # the words so far were salvaged
        self.assertIn("⚠️ (turn may be incomplete)", self.tg.sent)

    def test_a_usage_limit_is_flagged_for_the_app(self):
        self.run_turn(FakePopen(['{"t": "err", "text": "You have hit your usage limit"}']))
        self.assertTrue(self.st.limit_hit)
        self.run_turn(FakePopen(['{"t": "result", "text": "all good"}']), st=self.st)
        self.assertFalse(self.st.limit_hit)


class LaunchTests(Case):
    def test_a_missing_cli_is_retried_once_then_explained(self):
        calls = []

        def popen(*a, **k):
            calls.append(a[0])
            raise FileNotFoundError(a[0][0])
        with mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0):
            out = self.run_turn(None, popen=popen)
        self.assertEqual(len(calls), 2)
        self.assertIn("'fake' CLI not found (fake-agent)", out[1])
        self.assertIn("TG_AGENT_FAKE_BIN", out[1])

    def test_a_cli_back_after_an_update_runs(self):
        proc = FakePopen(['{"t": "result", "text": "hi"}'])
        attempts = iter([FileNotFoundError("updating"), proc])

        def popen(*a, **k):
            x = next(attempts)
            if isinstance(x, BaseException):
                raise x
            return x
        with mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0):
            self.assertEqual(self.run_turn(proc, popen=popen), ("s-1", None))

    def test_a_cli_that_cannot_run_says_why(self):
        def popen(*a, **k):
            raise PermissionError("not executable")
        out = self.run_turn(None, popen=popen)
        self.assertIn("Couldn't start the 'fake' CLI (fake-agent): not executable", out[1])

    def test_a_refused_batch_file_says_where_to_fix_it(self):
        with mock.patch.object(agent, "fit_command_line", side_effect=ValueError("a .bat file is not run")):
            out = self.run_turn(None, popen=mock.Mock())
        self.assertEqual(out[1], "⚠️ a .bat file is not run (TG_AGENT_FAKE_BIN in secrets.env).")

    def test_a_failed_start_closes_the_progress_card(self):
        class CardTG(TG):
            def send_card(self, chat_id, text, markup=None, html=False, silent=True):
                return 77

            def edit_message(self, *a, **k):
                return True
        tg = CardTG()
        r = agent.Runner(tg, cfg(), ScriptBackend(), "p", TMP, None, 1, ChatState(cwd=TMP))
        with mock.patch.object(agent.subprocess, "Popen", side_effect=PermissionError("no")), \
                mock.patch.object(r.card, "finish") as finish:
            out = r.run()
        finish.assert_called_once_with("failed")
        self.assertIn("Couldn't start", out[1])

    def test_feed_stdin_survives_a_dead_pipe(self):
        for write_err, close_err in ((BrokenPipeError(), None), (None, OSError()), (ValueError(), ValueError())):
            stdin = mock.Mock()
            stdin.buffer.write.side_effect = write_err
            stdin.close.side_effect = close_err
            agent.feed_stdin(mock.Mock(stdin=stdin), "prompt")
            stdin.close.assert_called_once()

    def test_feed_stdin_sends_utf8_bytes(self):
        buf = io.BytesIO()
        stdin = mock.Mock(buffer=buf)
        agent.feed_stdin(mock.Mock(stdin=stdin), "ü\nline")
        self.assertEqual(buf.getvalue(), "ü\nline".encode())
        stdin.close.assert_called_once()


class ReapTests(unittest.TestCase):
    class Stubborn:
        def __init__(self, timeouts):
            self.timeouts = timeouts
            self.stdout, self.stderr = mock.Mock(), None

        def wait(self, timeout=None):
            if self.timeouts:
                self.timeouts -= 1
                raise subprocess.TimeoutExpired("cli", timeout)
            return 0

    def reap(self, timeouts):
        p, seen = self.Stubborn(timeouts), []
        stopped = agent._reap(p, lambda: seen.append("term"), lambda: seen.append("kill"))
        return stopped, seen, p

    def test_a_clean_exit_needs_no_signal(self):
        stopped, seen, p = self.reap(0)
        self.assertEqual((stopped, seen), (False, []))
        p.stdout.close.assert_called_once()

    def test_term_then_kill_for_a_process_that_will_not_go(self):
        self.assertEqual(self.reap(1)[:2], (True, ["term"]))
        self.assertEqual(self.reap(2)[:2], (True, ["term", "kill"]))
        stopped, seen, p = self.reap(3)                    # even SIGKILL is not waited out
        self.assertEqual((stopped, seen), (True, ["term", "kill"]))
        p.stdout.close.assert_called_once()

    def test_a_pipe_that_fails_to_close_is_ignored(self):
        p = self.Stubborn(0)
        p.stdout.close.side_effect = OSError("bad fd")
        self.assertFalse(agent._reap(p, None, None))


class SendFilesTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = os.path.realpath(t.name)
        self.tg = mock.Mock()
        self.tg.send_document.return_value = True
        self.sent = lambda: [c.args[1] for c in self.tg.send.call_args_list]

    def file(self, name, data="x"):
        p = os.path.join(self.dir, name)
        with open(p, "w") as f:
            f.write(data)
        return p

    def send(self, new=(), requested=(), **cfg_kw):
        c = cfg(**cfg_kw)
        with mock.patch.object(agent.outputs, "new_files", return_value=list(new)):
            agent._send_new_files(self.tg, c, 1, self.dir, set(), set(), 0, list(requested))

    def test_a_requested_path_that_is_not_a_file_is_reported(self):
        self.send(requested=[self.dir, os.path.join(self.dir, "missing.txt")])
        self.assertEqual(len(self.sent()), 2)
        self.assertTrue(all(t.startswith("❌ Can't send ") for t in self.sent()))
        self.tg.send_document.assert_not_called()

    def test_a_failing_scan_does_not_fail_the_turn(self):
        with mock.patch.object(agent.outputs, "new_files", side_effect=OSError("perm")), \
                self.assertLogs(agent.logger, "WARNING"):
            agent._send_new_files(self.tg, cfg(), 1, self.dir, set(), set(), 0, [])
        self.tg.send.assert_not_called()

    def test_a_file_gone_since_the_scan_is_skipped(self):
        self.send(new=[os.path.join(self.dir, "gone.txt"), self.file("here.txt")])
        self.assertEqual([c.args[2] for c in self.tg.send_document.call_args_list], ["📎 here.txt"])

    def test_too_big_and_failed_uploads_say_where_the_file_is(self):
        big, bad = self.file("big.bin", "x" * 10), self.file("bad.txt")
        self.tg.send_document.return_value = False
        with mock.patch.object(outputs, "MAX_BYTES", 5):
            self.send(new=[big])
        self.assertIn("big.bin is over 50 MB", self.sent()[-1])
        self.assertIn(big, self.sent()[-1])
        self.send(new=[bad])
        self.assertEqual(self.sent()[-1], f"❌ Couldn't send bad.txt - it's at:\n{bad}")

    def test_files_over_the_cap_are_listed_not_sent(self):
        paths = [self.file(f"f{i:02}.txt") for i in range(outputs.MAX_SEND + 22)]
        self.send(new=paths)
        self.assertEqual(self.tg.send_document.call_count, outputs.MAX_SEND)
        note = self.sent()[-1]
        self.assertTrue(note.startswith("📦 22 more new file(s) not attached:\n"))
        self.assertTrue(note.endswith("\n…"))
        self.assertEqual(note.count(".txt"), 20)

    def test_a_file_outside_the_folder_is_named_by_its_full_path(self):
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".txt") as f:
            outside = os.path.realpath(f.name)
        self.addCleanup(os.remove, outside)
        self.send(new=[outside])
        self.assertEqual(self.tg.send_document.call_args.args[2], f"📎 {outside}")

    def test_no_document_support_sends_nothing(self):
        tg = TG()
        agent._send_new_files(tg, cfg(), 1, self.dir, set(), set(), 0, [self.file("a.txt")])
        self.assertEqual(tg.sent, [])


class JournalTests(unittest.TestCase):
    def test_a_failing_journal_does_not_fail_the_run(self):
        st = ChatState(cwd=TMP)
        st.journal = mock.Mock(side_effect=RuntimeError("disk"))
        r = agent.Runner(TG(), cfg(), ScriptBackend(), "p", TMP, None, 1, st)
        with self.assertLogs(agent.logger, "WARNING"):
            r.journal(pid=1)
        st.journal = None
        r.journal(pid=2)                                     # no journal: nothing to do


if __name__ == "__main__":
    unittest.main()
