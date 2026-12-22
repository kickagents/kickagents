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

from agentbot import agent, outputs, render, secretfiles, secretsend  # noqa: E402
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


    def test_a_choice_other_than_y_never_sends(self):
        for i, suffix in enumerate((":Y", "", ":yes", ":n", ":")):
            self.turn({f"{i}.env": "TOKEN=abc\n"})
            _, yes, _ = self.offer()
            self.bot.store.get(1).last_tap = None
            self.assertEqual(self.tap(yes[:-2] + suffix), "Kept masked", suffix)
        self.assertFalse(any("unmasked" in d[2] for d in self.bot.tg.documents))

    def test_an_expired_tap_uses_up_the_offer(self):
        later = time.monotonic() + secretsend.OFFER_TTL_SEC + 1
        with mock.patch.object(secretsend.time, "monotonic", return_value=later):
            self.tap(self.yes)
        self.assertEqual(secretsend._offers, {})
        self.bot.store.get(1).last_tap = None
        self.assertEqual(self.tap(self.yes), "This button has expired")
        self.assertEqual(self.bot.tg.documents, [])

    def test_expired_offers_are_dropped_when_a_new_one_is_made(self):
        old = set(secretsend._offers)
        later = time.monotonic() + secretsend.OFFER_TTL_SEC + 1
        with mock.patch.object(secretsend.time, "monotonic", return_value=later):
            self.turn({"b.env": "X=1\n"})
        self.assertEqual(len(secretsend._offers), 1)
        self.assertFalse(old & set(secretsend._offers))

    def test_a_file_over_the_telegram_limit_is_not_sent(self):
        with mock.patch.object(outputs, "MAX_BYTES", 3):
            self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertEqual(self.bot.tg.documents, [])
        self.assertIn("too big for Telegram", self.bot.tg.edits[-1][2])

    def test_a_failed_upload_says_so_and_the_offer_is_used_up(self):
        with mock.patch.object(self.bot.tg, "send_document", return_value=False):
            self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertIn("Couldn't send .env", self.bot.tg.edits[-1][2])
        self.bot.store.get(1).last_tap = None
        self.assertEqual(self.tap(self.yes), "This button has expired")

    def test_a_file_that_disappears_while_sending_is_gone(self):
        with mock.patch.object(secretsend, "_signature", return_value=None):
            self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertIn("no longer there", self.bot.tg.edits[-1][2])
        self.assertEqual(self.bot.tg.documents, [])

    def test_a_folder_in_place_of_the_file_is_gone(self):
        os.remove(self.path)
        os.mkdir(self.path)
        self.assertEqual(self.tap(self.yes), "Not sent")
        self.assertEqual(self.bot.tg.documents, [])

    def test_expired_message_without_text_gets_a_lock(self):
        secretsend._offers.clear()
        msg = {"chat": {"id": 1}, "message_id": 7}
        self.bot.handle_callback({"id": "q", "from": {"id": 1}, "message": msg, "data": self.yes})
        self.assertEqual(self.bot.tg.edits[-1][2], "🔒\n\n(expired)")


class SendSecretTests(Case):
    """send_secret on its own: masking failures and transports without buttons."""

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, ".env")
        write(self.path, "TOKEN=abc\n")
        self.sent = []

    def send(self, ok=True):
        def send(chat_id, path, caption):
            with open(path, encoding="utf-8") as f:
                self.sent.append((chat_id, os.path.basename(path), caption, f.read()))
            self.sent_from = path
            return ok
        return send

    def test_masked_copy_comes_from_a_temp_folder_that_is_removed(self):
        secretsend.send_secret(self.bot.tg, self.send(), 1, self.path, ".env")
        self.assertEqual(self.sent, [(1, ".env", "📎 .env (secret values masked)", "TOKEN=***\n")])
        self.assertFalse(self.sent_from.startswith(self.dir))
        self.assertFalse(os.path.exists(os.path.dirname(self.sent_from)))
        self.assertEqual(os.listdir(self.dir), [".env"])

    def test_an_unwritable_temp_folder_means_not_sent_masked(self):
        missing = os.path.join(self.dir, "no", "such")
        with mock.patch.object(secretsend.tempfile, "mkdtemp", return_value=missing):
            secretsend.send_secret(self.bot.tg, self.send(), 1, self.path, ".env")
        self.assertEqual(self.sent, [])
        text = self.bot.tg.markup[-1][1]
        self.assertIn("not sent", text)
        self.assertEqual(text, render.secret_offer_text(".env", self.path, False, True))

    def test_a_failed_masked_upload_is_offered_as_not_sent(self):
        secretsend.send_secret(self.bot.tg, self.send(ok=False), 1, self.path, ".env", created=False)
        self.assertEqual(self.bot.tg.markup[-1][1],
                         render.secret_offer_text(".env", self.path, False, False))

    def test_without_buttons_only_the_safe_part_goes_out(self):
        class Plain:
            def __init__(self):
                self.notes = []

            def send(self, chat_id, text):
                self.notes.append((chat_id, text))

        tg = Plain()
        secretsend.send_secret(tg, self.send(), 1, self.path, ".env")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(tg.notes, [])                  # the masked copy is enough
        self.assertEqual(secretsend._offers, {})        # nothing to tap, nothing kept
        key = os.path.join(self.dir, "id_rsa")
        write(key, "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
        secretsend.send_secret(tg, self.send(), 1, key, "id_rsa")
        self.assertEqual(len(self.sent), 1)             # the key itself never goes out
        self.assertEqual(tg.notes, [(1, render.secret_note("id_rsa", key, True))])

    def test_offer_for_a_file_already_gone_is_still_one_shot(self):
        os.remove(self.path)
        with mock.patch.object(secretfiles, "masked_content", return_value="X=***\n"):
            secretsend.send_secret(self.bot.tg, self.send(), 1, self.path, ".env")
        (offer,) = secretsend._offers.values()
        self.assertIsNone(offer.signature)
        _, yes, _ = self.offer()
        self.assertEqual(self.tap(yes), "Not sent")
        self.assertEqual(secretsend._offers, {})


if __name__ == "__main__":
    unittest.main()
