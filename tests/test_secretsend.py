"""Secret files go out masked with a Send unmasked / Keep masked offer (secretsend.py)."""

import dataclasses
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from test_app import FakeTG, cfg, fake_app  # noqa: E402

from agentbot import agent, outputs, render, secretsend  # noqa: E402
from agentbot.config import Project  # noqa: E402


class TG(FakeTG):
    """FakeTG that also keeps what each sent document contained."""

    def send_document(self, chat_id, path, caption=""):
        with open(path, encoding="utf-8") as f:
            self.documents.append((chat_id, path, caption, f.read()))
        return True


def write(path, data):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(data)


class Case(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.dir = os.path.realpath(self._d.name)
        secretsend._offers.clear()
        self.addCleanup(secretsend._offers.clear)
        err = mock.patch.object(sys, "stderr", io.StringIO())
        err.start()
        self.addCleanup(err.stop)
        c = dataclasses.replace(cfg((Project("proj", self.dir),)), send_generated_files=True)
        self.bot = fake_app(c)
        self.bot.tg = TG()

    def turn(self, files, requested=(), redact=True):
        """One agent turn that creates `files` ({name: text}) and asks for `requested`."""
        before, since = outputs.snapshot(self.dir), time.time()
        for name, text in files.items():
            write(os.path.join(self.dir, name), text)
        c = dataclasses.replace(self.bot.cfg, redact_secrets=redact)
        agent._send_new_files(self.bot.tg, c, 1, self.dir, before, set(), since,
                              [os.path.join(self.dir, r) for r in requested])

    def offer(self, i=-1):
        _chat, text, markup = self.bot.tg.markup[i]
        row = markup["inline_keyboard"][0]
        return text, row[0]["callback_data"], row[1]["callback_data"]

    def tap(self, data, chat_id=1, user=1, text=None):
        n = len(self.bot.tg.cbq)
        msg = {"chat": {"id": chat_id}, "message_id": 7, "text": text or "msg"}
        self.bot.handle_callback({"id": "q", "from": {"id": user}, "message": msg,
                                  "data": data})
        answers = self.bot.tg.cbq[n:]
        self.assertLessEqual(len(answers), 1)
        return answers[0][1] if answers else None


class OfferTests(Case):
    def test_env_masked_copy_then_offer_with_warning(self):
        self.turn({".env": "TOKEN=abc\n"})
        docs = self.bot.tg.documents
        self.assertEqual([d[3] for d in docs], ["TOKEN=***\n"])
        text, yes, no = self.offer()
        self.assertIn("masked", text)
        self.assertIn("not end-to-end encrypted", text)
        self.assertIn("own risk", text)
        self.assertTrue(yes.startswith("sf:") and yes.endswith(":y"))
        self.assertEqual(yes[:-1], no[:-1])
        self.assertLess(len(yes.encode()), 64)
        labels = [b["text"] for b in self.bot.tg.markup[-1][2]["inline_keyboard"][0]]
        self.assertEqual(labels, ["⚠️ Send unmasked", "Keep masked"])

    def test_key_gets_note_and_offer_in_one_message(self):
        self.turn({"id_rsa": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"})
        self.assertEqual(self.bot.tg.documents, [])
        text, _, _ = self.offer()
        self.assertTrue(text.startswith("🔒 id_rsa created (secret file, not sent)"))
        self.assertIn(render.SECRET_RISK, text)

    def test_requested_secret_is_offered_not_sent_raw(self):
        write(os.path.join(self.dir, "server.pem"), "-----BEGIN CERTIFICATE-----\nx\n")
        self.turn({}, requested=["server.pem"])
        self.assertEqual(self.bot.tg.documents, [])
        text, _, _ = self.offer()
        self.assertTrue(text.startswith("🔒 server.pem (secret file, not sent)"))

    def test_masking_off_sends_as_is_without_asking(self):
        self.turn({".env": "TOKEN=abc\n"}, redact=False)
        self.assertEqual([d[3] for d in self.bot.tg.documents], ["TOKEN=abc\n"])
        self.assertEqual(self.bot.tg.markup, [])

    def test_normal_file_no_offer(self):
        self.turn({"report.md": "hi\n"})
        self.assertEqual(self.bot.tg.markup, [])


class CallbackTests(Case):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, ".env")
        self.turn({".env": "TOKEN=abc\n"})
        self.text, self.yes, self.no = self.offer()
        self.bot.tg.documents.clear()

    def test_send_unmasked_sends_the_original_and_records_it(self):
        self.assertEqual(self.tap(self.yes), "Sent")
        self.assertEqual(self.bot.tg.documents,
                         [(1, self.path, "📎 .env (unmasked)", "TOKEN=abc\n")])
        edited = self.bot.tg.edits[-1]
        self.assertEqual(edited[:2], (1, 7))
        self.assertIn("Unmasked file sent at your request.", edited[2])
        self.assertNotIn(render.SECRET_RISK, edited[2])
        self.assertIsNone(edited[3])                               # buttons removed

    def test_changed_file_is_read_fresh_and_flagged(self):
        write(self.path, "TOKEN=new-value-longer\n")
        self.tap(self.yes)
        self.assertEqual(self.bot.tg.documents[0][3], "TOKEN=new-value-longer\n")
        self.assertIn("changed since this message", self.bot.tg.edits[-1][2])

    def test_vanished_file_is_not_sent(self):
        os.remove(self.path)
        self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertEqual(self.bot.tg.documents, [])
        self.assertIn("no longer there", self.bot.tg.edits[-1][2])

    def test_keep_masked_only_removes_the_buttons(self):
        self.assertEqual(self.tap(self.no), "Kept masked")
        self.assertEqual(self.bot.tg.documents, [])
        self.assertEqual(self.bot.tg.edits[-1], (1, 7, self.text, None))

    def test_one_shot(self):
        self.tap(self.yes)
        self.assertIsNone(self.tap(self.yes))             # a double tap: acted on once
        self.bot.store.get(1).last_tap = None             # a later tap
        self.assertEqual(self.tap(self.yes, text=self.text), "This button has expired")
        self.assertEqual(len(self.bot.tg.documents), 1)
        self.assertTrue(self.bot.tg.edits[-1][2].endswith("(expired)"))

    def test_expires(self):
        later = time.monotonic() + secretsend.OFFER_TTL_SEC + 1
        with mock.patch.object(secretsend.time, "monotonic", return_value=later):
            self.assertEqual(self.tap(self.yes), "This button has expired")
        self.assertEqual(self.bot.tg.documents, [])

    def test_unknown_token_like_after_restart(self):
        secretsend._offers.clear()
        self.assertEqual(self.tap(self.yes), "This button has expired")
        self.assertEqual(self.tap("sf:"), "This button has expired")
        self.assertEqual(self.bot.tg.documents, [])

    def test_other_chat_or_stranger_cannot_use_it(self):
        self.bot.cfg = dataclasses.replace(self.bot.cfg, allowed_ids={1, 2})
        self.assertEqual(self.tap(self.yes, chat_id=2, user=2), "This button has expired")
        self.tap(self.yes, user=99)                   # not allowed: ignored
        self.assertEqual(self.bot.tg.documents, [])
        self.assertEqual(self.tap(self.yes), "Sent")      # the owner still can

    def test_path_no_longer_allowed(self):
        self.bot.cfg = dataclasses.replace(self.bot.cfg, projects=(
            Project("other", os.path.join(self.dir, "elsewhere")),))
        os.makedirs(os.path.join(self.dir, "elsewhere"))
        self.bot.store.get(1).cwd = os.path.join(self.dir, "elsewhere")
        self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertEqual(self.bot.tg.documents, [])


if __name__ == "__main__":
    unittest.main()
