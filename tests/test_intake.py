"""Message intake (agentbot/intake.py): failed downloads, cancellation, the long-text and
album timers' late paths, the one-request-per-chat claim, and the worker's error handling.
The agent run itself is replaced (`run_stream` / `_spawn`): these tests are about what the
intake does around it."""

import dataclasses
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from test_app import cfg, fake_app  # noqa: E402

from agentbot import backends, intake, telegram  # noqa: E402
from agentbot.config import Project  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = os.path.realpath(t.name)
        self.uploads = os.path.join(self.tmp, "uploads")
        p = mock.patch.object(intake.config, "upload_dir", return_value=self.uploads)
        p.start()
        self.addCleanup(p.stop)
        c = dataclasses.replace(cfg(restrict_to_project=False), log_path=os.path.join(self.tmp, "audit.log"))
        self.bot = fake_app(c)
        self.bot.persist = mock.Mock()
        self.st = self.bot.store.get(1)
        self.spawned = []
        self.bot._spawn = lambda chat_id, st, user_id, prompt: self.spawned.append(prompt)
        self.downloads = []
        self.bot.tg.download = self.download
        self.fail_ids = set()

    def download(self, file_id, dest):
        if file_id in self.fail_ids:
            return False
        if file_id == "big":
            raise telegram.FileTooBig()
        if file_id == "boom":
            raise RuntimeError("transport bug")
        with open(dest, "w") as f:
            f.write(file_id)
        self.downloads.append(dest)
        return True

    def sent(self):
        return [t for _c, t in self.bot.tg.sent]


class DeliverTests(Case):
    def setUp(self):
        super().setUp()
        self.st.running = True                     # claimed, as _deliver expects

    def test_every_download_failing_says_so_and_frees_the_chat(self):
        self.fail_ids = {"a", "b"}
        self.bot._deliver(1, self.st, 1, "look", [("a", "a.txt"), ("b", "b.txt")])
        self.assertEqual(self.sent(), ["❌ Couldn't download the attachments."])
        self.assertFalse(self.st.running)
        self.assertEqual(self.spawned, [])
        self.st.running = True
        self.bot._deliver(1, self.st, 1, "", [("a", "a.txt")])
        self.assertEqual(self.sent()[-1], "❌ Couldn't download the attachment.")

    def test_only_too_big_files_get_only_the_size_note(self):
        self.bot._deliver(1, self.st, 1, "", [("big", "/x/../huge.bin"), ("big", "")])
        (text,) = self.sent()
        self.assertIn("huge.bin, attachment", text)
        self.assertFalse(self.st.running)

    def test_some_failed_are_counted_and_the_rest_runs(self):
        self.fail_ids = {"a"}
        self.bot._deliver(1, self.st, 1, "", [("a", "a.txt"), ("b", "b.txt"), ("c", "c.txt")])
        self.assertIn("📎 Saved 2 files (1 failed to download): b.txt, c.txt", self.sent()[-1])
        (prompt,) = self.spawned
        self.assertTrue(prompt.startswith("Look at the attached files and help with it."))
        self.assertEqual(prompt.count("[Attached file saved at: "), 2)

    def test_one_file_with_a_caption(self):
        self.bot._deliver(1, self.st, 1, "summarise", [("a", "a.txt")])
        self.assertTrue(self.spawned[0].startswith("summarise\n\n[Attached file saved at: "))
        self.assertIn("Saved 1 file:", self.sent()[-1])

    def test_cancel_during_the_download_starts_nothing(self):
        self.st.cancelled = True
        self.bot._deliver(1, self.st, 1, "x", [("a", "a.txt")])
        self.assertEqual(self.spawned, [])
        self.assertFalse(self.st.running)

    def test_an_unexpected_error_frees_the_chat_and_is_raised(self):
        with self.assertRaises(RuntimeError):
            self.bot._deliver(1, self.st, 1, "x", [("boom", "a.txt")])
        self.assertFalse(self.st.running)

    def test_a_repeated_name_gets_a_number(self):
        self.bot._deliver(1, self.st, 1, "", [("a", "r.txt"), ("b", "r.txt"), ("c", "r.txt")])
        self.assertEqual([os.path.basename(p) for p in self.downloads], ["r.txt", "r-1.txt", "r-2.txt"])

    def test_a_name_that_tries_to_leave_the_folder_stays_inside(self):
        self.bot._deliver(1, self.st, 1, "", [("a", "../../etc/passwd"), ("b", "")])
        self.assertEqual([os.path.dirname(p) for p in self.downloads], [self.uploads] * 2)
        self.assertEqual([os.path.basename(p) for p in self.downloads], ["passwd", "attachment"])

    @unittest.skipIf(os.name == "nt", "Unix folder modes")
    def test_the_upload_folder_is_private(self):
        os.makedirs(self.uploads, mode=0o755)
        os.chmod(self.uploads, 0o755)
        self.bot._deliver(1, self.st, 1, "", [("a", "a.txt")])
        self.assertEqual(os.stat(self.uploads).st_mode & 0o777, 0o700)

    def test_an_upload_folder_that_cannot_be_made_fails_the_download(self):
        with open(os.path.join(self.tmp, "file"), "w"):
            pass
        with mock.patch.object(intake.config, "upload_dir", return_value=os.path.join(self.tmp, "file", "up")):
            self.bot._deliver(1, self.st, 1, "", [("a", "a.txt")])
        self.assertEqual(self.sent(), ["❌ Couldn't download the attachment."])
        self.assertEqual(self.downloads, [])


class PruneTests(unittest.TestCase):
    def test_old_uploads_go_new_ones_and_folders_stay(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for name, age_days in (("old.txt", intake.UPLOAD_KEEP_DAYS + 1), ("new.txt", 1)):
                p = os.path.join(d, name)
                with open(p, "w"):
                    pass
                t = now - age_days * 86400
                os.utime(p, (t, t))
            os.mkdir(os.path.join(d, "sub"))
            old = now - (intake.UPLOAD_KEEP_DAYS + 5) * 86400
            os.utime(os.path.join(d, "sub"), (old, old))
            intake._prune_uploads(d, now=now)
            self.assertEqual(sorted(os.listdir(d)), ["new.txt", "sub"])

    def test_a_missing_folder_is_fine(self):
        intake._prune_uploads(os.path.join(tempfile.gettempdir(), "kickagents-no-such-dir-xyz"))


class AttachmentMetaTests(unittest.TestCase):
    def test_kinds_and_default_names(self):
        M = intake._attachment_meta
        self.assertEqual(M({"voice": {"file_id": "v", "file_unique_id": "u"}}), ("v", "voice_u.ogg"))
        self.assertEqual(M({"video": {"file_id": "v"}}), ("v", "video_f.mp4"))
        self.assertEqual(M({"audio": {"file_id": "a", "file_name": "song.flac"}}), ("a", "song.flac"))
        self.assertEqual(M({"photo": [{"file_id": "s"}, {"file_id": "l", "file_unique_id": "L"}]}),
                         ("l", "photo_L.jpg"))
        self.assertEqual(M({"photo": [{"file_id": "s"}]}), ("s", "photo_img.jpg"))
        for msg in ({}, {"photo": []}, {"document": {"file_name": "x"}}, {"document": "x"}, {"sticker": {}}):
            self.assertIsNone(M(msg))


class TimerFlushTests(Case):
    """What the album / long-text timers do when they fire late."""

    def test_nothing_buffered_does_nothing(self):
        self.bot._flush_text(1)
        self.bot._flush_album((1, "g"))
        self.assertEqual((self.sent(), self.spawned), ([], []))

    def test_a_joined_text_over_the_limit_is_refused(self):
        self.st.active = True
        self.bot._bursts[1] = {"parts": ["a" * 5000, "b" * 5000], "user_id": 1, "timer": None}
        self.bot._flush_text(1)
        self.assertEqual(self.sent(), ["⛔ Message too long (>8000)."])
        self.assertFalse(self.st.running)

    def test_a_single_part_runs_without_the_joined_note(self):
        self.st.active = True
        self.bot._bursts[1] = {"parts": ["x" * 4000], "user_id": 1, "timer": None}
        with mock.patch.object(self.bot, "_deliver") as deliver:
            self.bot._flush_text(1)
        deliver.assert_called_once_with(1, self.st, 1, "x" * 4000, [])
        self.assertEqual(self.sent(), [])

    def test_a_late_flush_on_a_busy_chat_is_told_to_wait(self):
        self.st.active = self.st.running = True
        self.bot._bursts[1] = {"parts": ["p1", "p2"], "user_id": 1, "timer": None}
        self.bot._albums[(1, "g")] = {"metas": [("a", "a.txt")], "text": "", "user_id": 1, "timer": None}
        with mock.patch.object(self.bot, "_deliver") as deliver:
            self.bot._flush_text(1)
            self.bot._flush_album((1, "g"))
        deliver.assert_not_called()
        self.assertEqual(len([t for t in self.sent() if "already running" in t]), 2)

    def test_without_a_project_the_task_is_kept_for_later(self):
        proj = Project("p", self.tmp)
        self.bot.cfg = dataclasses.replace(self.bot.cfg, projects=(proj,), restrict_to_project=True)
        self.st.cwd = os.path.dirname(self.tmp)                     # outside every project
        self.bot._bursts[1] = {"parts": ["long task"], "user_id": 1, "timer": None}
        self.bot._albums[(1, "g")] = {"metas": [("a", "a.txt")], "text": "see", "user_id": 1, "timer": None}
        with mock.patch.object(intake.ui, "send") as picker:
            self.bot._flush_text(1)
            self.assertEqual(self.st.pending_prompt, {"user_id": 1, "text": "long task", "metas": []})
            self.bot._flush_album((1, "g"))
        self.assertEqual(self.st.pending_prompt["metas"], [("a", "a.txt")])
        self.assertEqual([c.args[3] for c in picker.call_args_list], ["prj", "prj"])
        self.assertFalse(self.st.running)

    def test_a_pending_task_does_not_start_on_a_busy_chat(self):
        self.st.pending_prompt = {"user_id": 1, "text": "t", "metas": []}
        self.st.backend, self.st.backend_chosen = "claude", True
        self.st.running = True
        with mock.patch.object(self.bot, "_deliver") as deliver:
            self.assertTrue(self.bot.run_pending_prompt(1, self.st))
        deliver.assert_not_called()
        self.assertIsNone(self.st.pending_prompt)
        self.assertTrue(any("already running" in t for t in self.sent()))


class ClaimTests(Case):
    def test_a_stopping_request_is_waited_for(self):
        self.st.running, self.st.cancelled = True, True
        threading.Timer(0.1, lambda: setattr(self.st, "running", False)).start()
        self.assertTrue(self.bot._claim(1, self.st))
        self.assertTrue(self.st.running)
        self.assertFalse(self.st.cancelled)
        self.assertEqual(self.sent(), [])

    def test_a_request_that_does_not_stop_in_time_is_reported(self):
        self.st.running, self.st.cancelled = True, True
        with mock.patch.object(intake, "STOPPING_GRACE_SEC", 0.1):
            t0 = time.monotonic()
            self.assertFalse(self.bot._claim(1, self.st))
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(self.sent(), ["⏳ A request is already running. /cancel to stop it."])

    def test_a_running_request_that_is_not_stopping_is_reported_at_once(self):
        self.st.running = True
        t0 = time.monotonic()
        self.assertFalse(self.bot._claim(1, self.st))
        self.assertLess(time.monotonic() - t0, 0.5)


class HandleMessageTests(Case):
    def msg(self, **kw):
        return dict({"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "message_id": 3}, **kw)

    def test_an_empty_message_asks_for_text_or_a_file(self):
        self.st.active = True
        self.bot.handle_message(self.msg(sticker={"file_id": "s"}))
        self.assertEqual(self.sent(), ["Send text, or a file/photo, to the agent."])

    def test_a_caption_over_the_limit_is_refused(self):
        self.st.active = True
        self.bot.handle_message(self.msg(caption="x" * 8001, document={"file_id": "d"}))
        self.assertEqual(self.sent(), ["⛔ Message too long (>8000)."])
        self.assertEqual(self.downloads, [])

    def test_groups_and_strangers_are_ignored(self):
        self.bot.handle_message({"chat": {"id": -5, "type": "group"}, "from": {"id": 1}, "text": "hi"})
        self.bot.handle_message(self.msg(**{"from": {"id": 99}, "text": "hi"}))
        self.assertEqual((self.sent(), self.spawned), ([], []))


class WorkTests(Case):
    """_work: the agent thread. Whatever happens, the chat is released."""

    def work(self, result=("sess-2", ""), gen=None):
        st = self.st
        st.running, st.gen = True, 5
        backend = backends.get("claude")
        run = mock.Mock(side_effect=result) if isinstance(result, BaseException) else \
            mock.Mock(return_value=result)
        with mock.patch.object(intake, "run_stream", run):
            self.bot._work(1, st, 1, "prompt", "orig TOKEN=abcdefgh1234", backend, self.tmp,
                           "sess-1", st.gen if gen is None else gen)
        return run

    def assertReleased(self):
        self.assertFalse(self.st.running)
        self.assertFalse(self.st.cancelled)
        self.assertIsNone(self.st.proc)
        self.assertIsNone(self.st.journal)
        self.bot.persist.inflight_clear.assert_called_with(1)

    def audit(self):
        with open(self.bot.cfg.log_path, encoding="utf-8") as f:
            return f.read()

    def test_a_crash_in_the_runner_is_reported_and_audited(self):
        with mock.patch.object(intake.logger, "exception"):
            self.work(RuntimeError("kaputt"))
        self.assertEqual(self.sent(), ["❌ Request failed: kaputt"])
        self.assertIn('"event": "prompt_error"', self.audit())
        self.assertReleased()

    def test_a_crash_while_reporting_the_crash_is_swallowed(self):
        self.bot.tg.send = mock.Mock(side_effect=OSError("telegram down"))
        with mock.patch.object(intake.logger, "exception"):
            self.work(RuntimeError("kaputt"))
        self.assertReleased()

    def test_the_session_is_kept_and_the_prompt_audited_masked(self):
        self.work(("sess-2", ""))
        self.assertEqual(self.st.session, "sess-2")
        log = self.audit()
        self.assertIn('"event": "prompt"', log)
        self.assertNotIn("abcdefgh1234", log)
        self.assertReleased()

    def test_a_context_switch_during_the_run_keeps_the_new_context(self):
        self.st.session = "picked-meanwhile"
        self.work(("sess-2", ""), gen=4)                  # spawned under an older context
        self.assertEqual(self.st.session, "picked-meanwhile")
        self.bot.persist.save_chat.assert_not_called()

    def test_an_error_is_sent_unless_cancelled(self):
        self.work((None, "⚠️ claude exited 1"))
        self.assertEqual(self.sent(), ["⚠️ claude exited 1"])
        self.bot.tg.sent.clear()
        self.st.cancelled = True
        with mock.patch.object(intake, "run_stream", return_value=(None, "⚠️ x")):
            self.bot._work(1, self.st, 1, "p", "p", backends.get("claude"), self.tmp, None, self.st.gen)
        self.assertEqual(self.sent(), [])

    def test_login_and_limit_notices(self):
        self.st.auth_failed = True
        self.work((None, ""))
        self.assertIn("is not logged in", self.sent()[-1])
        self.st.auth_failed, self.st.limit_hit = False, True
        self.work((None, ""))
        self.assertIn("Usage limit reached", self.sent()[-1])

    def test_pro_can_take_over_the_notices(self):
        self.bot.hooks.on("auth_failed", lambda *a: True)
        self.st.auth_failed = True
        self.work((None, ""))
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    unittest.main()
