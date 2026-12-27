"""Telegram transport: retries, 429 retry_after, 400 fallback to plain text, secret
redaction on every send path, send_document, edits, get_updates.

A fake `urlopen` replays scripted answers (dicts become JSON bodies, exceptions are
raised) and records every request; `time.sleep` is replaced by a recorder so the retry
waits are asserted instead of slept."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from logcapture import bot_logs

from agentbot import telegram

TOKEN = "123456789:AA" + "b" * 33               # a Telegram-bot-token-shaped secret
GH = "ghp_" + "a" * 36                          # a GitHub-token-shaped secret


def http_error(code, body=b""):
    return urllib.error.HTTPError("https://api/x", code, "err", {}, io.BytesIO(body))


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeNet:
    """Scripted urlopen: each call pops the next outcome (default: {"ok": True})."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []                 # (method or url, params dict or raw bytes, timeout)

    def __call__(self, req, timeout=None):
        if isinstance(req, str):
            self.calls.append((req, None, timeout))
        else:
            method = req.full_url.rsplit("/", 1)[-1]
            ctype = req.headers.get("Content-type", "")
            if ctype.startswith("multipart/"):
                params = req.data
            else:
                params = dict(urllib.parse.parse_qsl(req.data.decode()))
            self.calls.append((method, params, timeout))
        out = self.outcomes.pop(0) if self.outcomes else {"ok": True}
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, bytes):
            return _Resp(out)
        return _Resp(json.dumps(out).encode())

    def methods(self):
        return [c[0] for c in self.calls]


def make_tg(redact=True, api_base="https://tg.example"):
    c = SimpleNamespace(api="https://tg.example/botT/", api_base=api_base,
                        bot_token="T", redact_secrets=redact)
    return telegram.Telegram(c)


class TransportCase(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        p = mock.patch.object(telegram.time, "sleep", self.sleeps.append)
        p.start()
        self.addCleanup(p.stop)
        self.stderr = io.StringIO()
        p2 = mock.patch.object(sys, "stderr", self.stderr)
        p2.start()
        self.addCleanup(p2.stop)
        bot_logs(self)

    def net(self, *outcomes):
        n = FakeNet(*outcomes)
        p = mock.patch.object(telegram.urllib.request, "urlopen", n)
        p.start()
        self.addCleanup(p.stop)
        return n


class CallRedactionTests(TransportCase):
    def test_call_masks_text_and_caption_without_touching_the_callers_dict(self):
        net = self.net()
        tg = make_tg()
        params = {"chat_id": 1, "text": f"token {TOKEN}", "caption": f"key {GH}"}
        tg.call("sendMessage", params)
        sent = net.calls[0][1]
        self.assertNotIn(TOKEN, sent["text"])
        self.assertNotIn(GH, sent["caption"])
        self.assertIn("[hidden]", sent["text"])
        self.assertIn(TOKEN, params["text"])           # caller's dict is not mutated

    def test_redaction_can_be_turned_off(self):
        net = self.net()
        make_tg(redact=False).call("sendMessage", {"text": TOKEN})
        self.assertEqual(net.calls[0][1]["text"], TOKEN)

    def test_call_without_text_passes_params_through(self):
        net = self.net({"ok": True, "result": 5})
        r = make_tg().call("getMe", {"x": "1"}, timeout=9)
        self.assertEqual(r["result"], 5)
        self.assertEqual(net.calls, [("getMe", {"x": "1"}, 9)])

    def test_non_string_text_is_not_redacted_or_broken(self):
        self.assertEqual(make_tg()._safe(42), 42)

    def test_default_api_base_used_for_file_api(self):
        tg = make_tg(api_base="")
        self.assertEqual(tg.file_api, "https://api.telegram.org/file/botT/")


class RetryTests(TransportCase):
    def test_400_falls_back_to_plain_text_once(self):
        net = self.net(http_error(400, b'{"description":"can\'t parse entities"}'), {"ok": True})
        make_tg().send(1, "**bold** <b>")
        self.assertEqual(net.methods(), ["sendMessage", "sendMessage"])
        first, second = net.calls[0][1], net.calls[1][1]
        self.assertEqual(first["parse_mode"], "HTML")
        self.assertIn("<b>bold</b>", first["text"])
        self.assertNotIn("parse_mode", second)
        self.assertNotIn("<b>bold</b>", second["text"])
        self.assertIn("bold", second["text"])
        self.assertEqual(self.sleeps, [])                # a 400 is not retried

    def test_429_honours_retry_after(self):
        net = self.net(http_error(429, b'{"ok":false,"parameters":{"retry_after":7}}'),
                       {"ok": True})
        self.assertTrue(make_tg()._raw_send(1, "hi", "HTML"))
        self.assertEqual(self.sleeps, [7])
        self.assertEqual(len(net.calls), 2)

    def test_429_retry_after_is_capped_at_30_seconds(self):
        self.net(http_error(429, b'{"parameters":{"retry_after":600}}'), {"ok": True})
        self.assertTrue(make_tg()._raw_send(1, "hi", None))
        self.assertEqual(self.sleeps, [30])

    def test_429_with_unreadable_body_uses_backoff(self):
        self.net(http_error(429, b"not json"), {"ok": True})
        self.assertTrue(make_tg()._raw_send(1, "hi", None))
        self.assertEqual(self.sleeps, [1.5])

    def test_5xx_gives_up_after_three_attempts_with_growing_backoff(self):
        net = self.net(http_error(502), http_error(502), http_error(502))
        self.assertFalse(make_tg()._raw_send(1, "hi", "HTML"))
        self.assertEqual(len(net.calls), 3)
        self.assertEqual(self.sleeps, [1.5, 3.0])
        self.assertIn("giving up", self.stderr.getvalue())

    def test_network_blip_is_retried(self):
        net = self.net(urllib.error.URLError("reset"), {"ok": True})
        self.assertTrue(make_tg()._raw_send(1, "hi", None))
        self.assertEqual(len(net.calls), 2)
        self.assertEqual(self.sleeps, [1.5])

    def test_network_down_gives_up(self):
        self.net(*[OSError("down")] * 3)
        self.assertFalse(make_tg()._raw_send(1, "hi", None, retries=3))
        self.assertIn("sendMessage failed", self.stderr.getvalue())

    def test_zero_retries_returns_false_without_calling(self):
        net = self.net()
        self.assertFalse(make_tg()._raw_send(1, "hi", None, retries=0))
        self.assertEqual(net.calls, [])

    def test_send_tries_html_then_plain_when_telegram_is_down(self):
        net = self.net(*[http_error(500)] * 6)
        make_tg().send(1, "hello")
        self.assertEqual(len(net.calls), 6)
        self.assertEqual([c[1].get("parse_mode") for c in net.calls],
                         ["HTML"] * 3 + [None] * 3)


    def test_an_approval_card_lost_to_a_network_blip_is_sent_again(self):
        # seen on Windows: "SSL: UNEXPECTED_EOF_WHILE_READING" lost the Allow/Deny card and
        # the request waited forever
        import ssl
        net = self.net(urllib.error.URLError(ssl.SSLEOFError("EOF")),
                       {"ok": True, "result": {"message_id": 9}})
        self.assertEqual(make_tg().send_card(1, "Allow?", {"inline_keyboard": []}), 9)
        self.assertEqual(len(net.calls), 2)
        self.assertEqual(self.sleeps, [1.5])

    def test_button_messages_and_edits_retry_a_network_blip_once(self):
        net = self.net(ConnectionResetError("reset"), {"ok": True},
                       ConnectionResetError("reset"), {"ok": True})
        tg = make_tg()
        tg.send_markup(1, "1/4 · Which agent?", {"inline_keyboard": []})
        self.assertTrue(tg.edit_message(1, 5, "Allowed"))
        self.assertEqual(net.methods(), ["sendMessage", "sendMessage",
                                         "editMessageText", "editMessageText"])

    def test_telegram_refusals_are_not_retried_as_network_errors(self):
        net = self.net(http_error(403))
        self.assertIsNone(make_tg().send_card(1, "x"))
        self.assertEqual(len(net.calls), 1)
        self.assertEqual(self.sleeps, [])

class SendTests(TransportCase):
    def test_empty_text_is_sent_as_placeholder(self):
        net = self.net()
        make_tg().send(1, "")
        self.assertEqual(net.calls[0][1]["text"], "(empty)")

    def test_secret_crossing_a_chunk_boundary_is_never_sent(self):
        net = self.net()
        key = ("-----BEGIN RSA PRIVATE KEY-----\n" + ("A" * 60 + "\n") * 120
               + "-----END RSA PRIVATE KEY-----")
        make_tg().send(1, "x" * 3000 + "\n\n" + key + "\n\n" + TOKEN)
        body = "".join(c[1]["text"] for c in net.calls)
        self.assertNotIn("A" * 60, body)
        self.assertNotIn(TOKEN, body)
        self.assertIn("[hidden]", body)

    def test_long_text_is_split_into_several_messages(self):
        net = self.net()
        make_tg().send(1, "\n\n".join(["para " + str(i) + " " + "w" * 200 for i in range(40)]))
        self.assertGreater(len(net.calls), 1)
        for _m, p, _t in net.calls:
            self.assertLessEqual(len(p["text"]), 4096)

    def test_transforms_apply_and_a_failing_one_is_skipped(self):
        net = self.net()
        tg = make_tg()

        def boom(_text):
            raise RuntimeError("bad transform")
        tg.text_transforms = [boom, lambda t: t.upper()]
        tg.send(1, "hello")
        self.assertIn("HELLO", net.calls[0][1]["text"])
        self.assertIn("text transform", self.stderr.getvalue())

    def test_transform_output_is_still_redacted_per_call(self):
        net = self.net()
        tg = make_tg()
        tg.text_transforms = [lambda t: t + " " + GH]   # a transform must not leak secrets
        tg.send(1, "hi")
        self.assertNotIn(GH, net.calls[0][1]["text"])

    def test_send_markup_masks_and_serialises_keyboard(self):
        net = self.net()
        kb = {"inline_keyboard": [[{"text": "ok", "callback_data": "a"}]]}
        make_tg().send_markup(1, f"key {GH}", kb)
        method, params, _ = net.calls[0]
        self.assertEqual(method, "sendMessage")
        self.assertNotIn(GH, params["text"])
        self.assertEqual(json.loads(params["reply_markup"]), kb)

    def test_send_markup_failure_falls_back_to_plain_send(self):
        net = self.net(http_error(400), {"ok": True})
        make_tg().send_markup(1, "pick one", {"inline_keyboard": []})
        self.assertEqual(len(net.calls), 2)
        self.assertNotIn("reply_markup", net.calls[1][1])
        self.assertEqual(net.calls[1][1]["parse_mode"], "HTML")
        self.assertIn("pick one", net.calls[1][1]["text"])


class DocumentTests(TransportCase):
    def setUp(self):
        super().setUp()
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)

    def _file(self, name="report.txt", data=b"hello file"):
        p = os.path.join(self.d.name, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_multipart_body_has_fields_file_and_masked_caption(self):
        net = self.net({"ok": True})
        # Windows file names cannot hold `"`, so the quote is only exercised elsewhere
        name = "we_ird.txt" if os.name == "nt" else 'we"ird.txt'
        ok = make_tg().send_document(7, self._file(name), caption=f"see {GH}")
        self.assertTrue(ok)
        method, body, timeout = net.calls[0]
        self.assertEqual(method, "sendDocument")
        self.assertEqual(timeout, 90)
        self.assertIn(b'name="chat_id"\r\n\r\n7\r\n', body)
        self.assertIn(b'filename="we_ird.txt"', body)
        self.assertIn(b"hello file", body)
        self.assertNotIn(GH.encode(), body)
        self.assertIn(b"[hidden]", body)

    def test_the_boundary_is_random_and_frames_the_file_once(self):
        bodies = []
        for _ in range(2):
            net = self.net({"ok": True})
            make_tg().send_document(7, self._file())
            bodies.append(net.calls[0][1])
        heads = [b.split(b"\r\n", 1)[0] for b in bodies]
        self.assertNotEqual(heads[0], heads[1])                  # a new boundary each time
        self.assertRegex(heads[0].decode(), r"^------kickagents-[0-9a-f]{32}$")
        self.assertEqual(bodies[0].count(heads[0]), 3)           # two parts + the end

    def test_caption_is_truncated_to_1024(self):
        net = self.net({"ok": True})
        make_tg().send_document(7, self._file(), caption="c" * 3000)
        body = net.calls[0][1]
        self.assertIn(b"c" * 1024 + b"\r\n", body)
        self.assertNotIn(b"c" * 1025, body)

    def test_no_caption_field_when_empty(self):
        net = self.net({"ok": True})
        make_tg().send_document(7, self._file())
        self.assertNotIn(b'name="caption"', net.calls[0][1])

    def test_redaction_off_keeps_caption(self):
        net = self.net({"ok": True})
        make_tg(redact=False).send_document(7, self._file(), caption=GH)
        self.assertIn(GH.encode(), net.calls[0][1])

    def test_too_large_file_is_refused_without_upload(self):
        net = self.net()
        with mock.patch.object(telegram, "MAX_DOCUMENT_BYTES", 3):
            self.assertFalse(make_tg().send_document(7, self._file()))
        self.assertEqual(net.calls, [])

    def test_telegram_not_ok_is_false(self):
        self.net({"ok": False})
        self.assertFalse(make_tg().send_document(7, self._file()))

    def test_http_error_and_missing_file_are_false(self):
        self.net(http_error(413))
        self.assertFalse(make_tg().send_document(7, self._file()))
        self.assertFalse(make_tg().send_document(7, os.path.join(self.d.name, "nope")))
        self.assertIn("sendDocument", self.stderr.getvalue())


class EditDeleteCardTests(TransportCase):
    def test_edit_needs_ids(self):
        net = self.net()
        tg = make_tg()
        self.assertFalse(tg.edit_message(None, 5, "t"))
        self.assertFalse(tg.edit_message(1, 0, "t"))
        self.assertEqual(net.calls, [])

    def test_edit_without_markup_clears_keyboard_and_masks(self):
        net = self.net()
        self.assertTrue(make_tg().edit_message(1, 5, f"t {GH}"))
        method, params, timeout = net.calls[0]
        self.assertEqual((method, timeout), ("editMessageText", 15))
        self.assertEqual(json.loads(params["reply_markup"]), {"inline_keyboard": []})
        self.assertNotIn(GH, params["text"])

    def test_edit_not_modified_in_body_counts_as_success(self):
        self.net(http_error(400, b'{"description":"Bad Request: message is not modified"}'))
        self.assertTrue(make_tg().edit_message(1, 5, "same"))

    def test_edit_other_error_is_false(self):
        self.net(http_error(400, b'{"description":"message to edit not found"}'))
        self.assertFalse(make_tg().edit_message(1, 5, "x"))
        self.assertIn("editMessageText", self.stderr.getvalue())

    def test_not_modified_helper(self):
        self.assertTrue(telegram._not_modified(Exception("message is not modified")))
        self.assertFalse(telegram._not_modified(Exception("other")))

        class Broken(Exception):
            def read(self):
                raise OSError("closed")
        self.assertFalse(telegram._not_modified(Broken("x")))

    def test_edit_429_keeps_the_real_retry_after(self):
        """CORE-E2E-22: the body is read for "not modified" first; retry_after must still
        come from it (once it fell back to the 5 s default)."""
        self.net(http_error(429, b'{"ok":false,"parameters":{"retry_after":17}}'))
        tg = make_tg()
        before = telegram.time.monotonic()
        self.assertFalse(tg.edit_message(1, 5, "x"))
        self.assertGreaterEqual(tg.retry_until - before, 16.5)
        self.assertTrue(tg.backing_off())

    def test_error_body_is_read_once_and_kept(self):
        err = http_error(400, b'{"description":"Bad Request: message is not modified"}')
        self.assertTrue(telegram._not_modified(err))
        self.assertIn("not modified", telegram._error_body(err))       # read again: kept

    def test_delete(self):
        net = self.net({"ok": True}, http_error(400))
        tg = make_tg()
        self.assertFalse(tg.delete_message(0, 1))
        self.assertTrue(tg.delete_message(1, 2))
        self.assertFalse(tg.delete_message(1, 3))
        self.assertEqual([c[1]["message_id"] for c in net.calls], ["2", "3"])

    def test_send_card_returns_message_id(self):
        net = self.net({"ok": True, "result": {"message_id": 99}}, {"ok": True, "result": None},
                       http_error(500))
        tg = make_tg()
        self.assertEqual(tg.send_card(1, "card", {"inline_keyboard": []}), 99)
        self.assertIn("reply_markup", net.calls[0][1])
        self.assertIsNone(tg.send_card(1, "card"))
        self.assertNotIn("reply_markup", net.calls[1][1])
        self.assertIsNone(tg.send_card(1, "card"))

    def test_answer_cbq_with_and_without_text_and_errors_swallowed(self):
        net = self.net({"ok": True}, {"ok": True}, http_error(400))
        tg = make_tg()
        tg.answer_cbq("q1")
        tg.answer_cbq("q2", "done")
        tg.answer_cbq("q3", "late")                       # must not raise
        self.assertNotIn("text", net.calls[0][1])
        self.assertEqual(net.calls[1][1]["text"], "done")
        self.assertIn("answerCallbackQuery", self.stderr.getvalue())

    def test_set_menu_is_chat_scoped_and_errors_swallowed(self):
        net = self.net({"ok": True}, http_error(500))
        tg = make_tg()
        tg.set_menu(42, [{"command": "help", "description": "Hilfe ü"}])
        tg.set_menu(42, [])
        params = net.calls[0][1]
        self.assertEqual(json.loads(params["scope"]), {"type": "chat", "chat_id": 42})
        self.assertEqual(json.loads(params["commands"])[0]["description"], "Hilfe ü")
        self.assertIn("setMyCommands", self.stderr.getvalue())


class UpdatesAndFilesTests(TransportCase):
    def test_get_updates_without_and_with_offset(self):
        net = self.net({"ok": True, "result": []}, {"ok": True, "result": [{"update_id": 3}]})
        tg = make_tg()
        tg.get_updates(None, timeout=5)
        r = tg.get_updates(3, timeout=5)
        self.assertEqual(r["result"][0]["update_id"], 3)
        p0, p1 = net.calls[0][1], net.calls[1][1]
        self.assertNotIn("offset", p0)
        self.assertEqual(p1["offset"], "3")
        self.assertEqual(json.loads(p0["allowed_updates"]), ["message", "callback_query"])
        self.assertEqual(net.calls[0][2], 20)              # long-poll timeout + 15

    def test_get_updates_propagates_errors_to_the_poll_loop(self):
        self.net(urllib.error.URLError("down"))
        with self.assertRaises(urllib.error.URLError):
            make_tg().get_updates(None)

    def test_download_writes_the_file(self):
        net = self.net({"ok": True, "result": {"file_path": "docs/a.txt"}}, b"payload")
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "a.txt")
            self.assertTrue(make_tg().download("F1", dest))
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"payload")
        self.assertEqual(net.calls[1][0], "https://tg.example/file/botT/docs/a.txt")

    def test_download_without_file_path_is_false(self):
        self.net({"ok": True, "result": {}})
        self.assertFalse(make_tg().download("F1", "/nonexistent/x"))

    def test_get_file_error_is_none(self):
        self.net(http_error(400))
        self.assertIsNone(make_tg().get_file_path("F1"))
        self.assertIn("getFile", self.stderr.getvalue())

    def test_a_file_over_20_mb_raises_file_too_big(self):
        # N8: getFile's 400 "file is too big" is told apart from other errors
        from agentbot import telegram
        self.net(http_error(400, b'{"ok":false,"error_code":400,'
                                 b'"description":"Bad Request: file is too big"}'))
        with self.assertRaises(telegram.FileTooBig):
            make_tg().download("F1", "/nonexistent/x")

    def test_a_download_cut_off_midway_leaves_no_half_file(self):
        class Cut(_Resp):
            def read(self, n=-1):
                if self.tell():
                    raise ConnectionResetError("cut off")
                return super().read(4)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(telegram.urllib.request, "urlopen",
                                  side_effect=[_Resp(b'{"ok": true, "result": {"file_path": "a"}}'),
                                               Cut(b"0123456789")]):
            dest = os.path.join(d, "a.bin")
            self.assertFalse(make_tg().download("F1", dest))
            self.assertFalse(os.path.exists(dest))

    def test_download_error_is_false(self):
        self.net({"ok": True, "result": {"file_path": "a"}}, urllib.error.URLError("x"))
        self.assertFalse(make_tg().download("F1", "/nonexistent/x"))
        self.assertIn("download", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
