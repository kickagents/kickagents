import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, backends, outputs  # noqa: E402
from agentbot.state import ChatState  # noqa: E402
from test_e2e import FakePopen, cfg  # noqa: E402


def write(path, data="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(data)


class NewFileDetectionTests(unittest.TestCase):
    def test_only_files_created_during_the_turn_count(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.path.join(d, "src", "app.py")
            write(old)
            before, since = outputs.snapshot(d), time.time()
            os.replace(self._tmp_copy(old), old)           # atomic rewrite of an old file
            new = os.path.join(d, "out", "report.md")
            write(new, "report")
            write(os.path.join(d, ".git", "objects", "ab"))  # hidden dir: skipped
            files = outputs.new_files(d, before, set(), since)
        self.assertEqual(files, [os.path.realpath(new)])

    def test_tool_reported_path_outside_cwd_is_included(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as other:
            before, since = outputs.snapshot(d), time.time()
            out = os.path.join(other, "chart.png")
            write(out, "png")
            files = outputs.new_files(d, before, {out}, since)
        self.assertEqual(files, [os.path.realpath(out)])

    def test_excluded_dirs_and_empty_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            before, since = outputs.snapshot(d), time.time()
            write(os.path.join(d, "uploads", "a.jpg"), "img")
            write(os.path.join(d, "empty.txt"), "")
            files = outputs.new_files(d, before, set(), since,
                                      exclude=(os.path.join(d, "uploads"),))
        self.assertEqual(files, [])

    @staticmethod
    def _tmp_copy(path):
        tmp = path + ".tmp"
        write(tmp, "edited")
        return tmp


class SendNewFilesE2ETests(unittest.TestCase):
    def test_file_created_by_the_agent_is_attached_to_the_reply(self):
        sent, docs = [], []

        class TG:
            def send(self, chat_id, text):
                sent.append(text)

            def send_document(self, chat_id, path, caption=""):
                docs.append((path, caption))
                return True

        stream = ['{"type":"result","result":"Wrote the report.","session_id":"s"}']
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "existing.txt"))
            st = ChatState(cwd=d)
            b = backends.get("claude")

            def popen(*a, **k):                         # the "agent" creates a file
                write(os.path.join(d, "report.pdf"), "%PDF")
                return FakePopen(list(stream))
            with mock.patch.object(agent.subprocess, "Popen", popen):
                agent.run_stream(TG(), cfg(), b, "make a report", d, None, 1, st)

        self.assertEqual([os.path.basename(p) for p, _ in docs], ["report.pdf"])
        self.assertEqual(docs[0][1], "📎 report.pdf")


class SendMarkerTests(unittest.TestCase):
    def test_requests_resolve_relative_paths_and_dedupe(self):
        text = "Here:\n[[send: plan/pic.png]]\n[[send: `/tmp/a.txt`]] and [[send: plan/pic.png]]"
        got = outputs.send_requests(text, "/work")
        self.assertEqual(got, [os.path.realpath("/work/plan/pic.png"),
                               os.path.realpath("/tmp/a.txt")])

    def test_an_unreachable_path_is_skipped_not_raised(self):
        real = os.path.realpath

        def flaky(p):
            if "srv" in p:
                raise FileNotFoundError("[WinError 53] The network path was not found")
            return real(p)
        with mock.patch.object(outputs.os.path, "realpath", flaky):
            got = outputs.send_requests("[[send: /srv/x.txt]]\n[[send: /work/a.txt]]", "/work")
        self.assertEqual(got, [real("/work/a.txt")])

    def test_markers_are_hidden_from_the_chat(self):
        text = "Sending it now.\n[[send: /x/pic.png]]\n\nDone [[send: /y]] here."
        self.assertEqual(outputs.strip_send_markers(text), "Sending it now.\n\nDone  here.")
        self.assertEqual(outputs.strip_send_markers("plain"), "plain")

    def test_existing_file_is_sent_on_request_and_marker_hidden(self):
        sent, docs, prompts = [], [], []

        class TG:
            def send(self, chat_id, text):
                sent.append(text)

            def send_document(self, chat_id, path, caption=""):
                docs.append((path, caption))
                return True

        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "plan", "pic.png"), "PNG")     # existed before the turn
            answer = "Here it is again.\\n[[send: plan/pic.png]]\\n[[send: missing.png]]"
            stream = ['{"type":"result","result":"%s","session_id":"s"}' % answer]
            st = ChatState(cwd=d)
            b = backends.get("claude")

            def popen(argv, *a, **k):
                prompts.append(" ".join(argv))
                return FakePopen(list(stream))
            with mock.patch.object(agent.subprocess, "Popen", popen):
                agent.run_stream(TG(), cfg(), b, "send the picture again", d, None, 1, st)

        self.assertIn("[[send:", prompts[0])                    # the agent was told how
        self.assertEqual([os.path.basename(p) for p, _ in docs], ["pic.png"])
        self.assertEqual(docs[0][1], "📎 " + os.path.join("plan", "pic.png"))   # native separators
        self.assertFalse(any("[[send:" in m for m in sent))     # marker never shown
        self.assertTrue(any("Here it is again." in m for m in sent))
        self.assertTrue(any("Can't send" in m and "missing.png" in m for m in sent))


    def test_an_agent_slash_command_gets_no_note_appended(self):
        # "/model" + the note made Claude answer: Model '[Telegram bot note: ...' not found,
        # and the [[send: /absolute/path]] example in that echo was then "sent"
        prompts = []

        class TG:
            def send(self, chat_id, text):
                pass

        with tempfile.TemporaryDirectory() as d:
            stream = ['{"type":"result","result":"ok","session_id":"s"}']

            def popen(argv, *a, **k):
                prompts.append(list(argv))
                return FakePopen(list(stream))
            with mock.patch.object(agent.subprocess, "Popen", popen):
                agent.run_stream(TG(), cfg(), backends.get("claude"), "/model", d, None, 1,
                                 ChatState(cwd=d))
        self.assertIn("/model", prompts[0])
        self.assertFalse(any("[[send:" in a for a in prompts[0]))

if __name__ == "__main__":
    unittest.main()


class SendRequestAllowlistTests(unittest.TestCase):
    def test_send_request_outside_the_projects_is_refused(self):
        import dataclasses
        from agentbot.config import Project
        docs = []

        class TG:
            def send(self, chat_id, text):
                pass

            def send_document(self, chat_id, path, caption=""):
                docs.append(path)
                return True

        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            proj, outside = os.path.join(d, "proj"), os.path.join(d, "outside.txt")
            write(os.path.join(proj, "ok.txt"))
            write(outside)
            c = dataclasses.replace(cfg(), projects=(Project("proj", proj),), restrict_to_project=True,
                                    send_generated_files=True)
            agent._send_new_files(TG(), c, 1, proj, {os.path.join(proj, "ok.txt"), outside}, set(),
                                  time.time(), [outside, os.path.join(proj, "ok.txt")])
        self.assertEqual(docs, [os.path.join(proj, "ok.txt")])
