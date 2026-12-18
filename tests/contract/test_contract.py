"""Contract tests: the bot only uses Bot API methods and parameters that exist in the official
spec snapshot, and the fake Bot API server used by the integration tests behaves like the
real one where the bot depends on it."""

import json
import os
import re
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tests", "integration"))
from fake_telegram import FakeTelegram, load_spec  # noqa: E402

TOKEN = "123:TEST"


def source_methods():
    """Bot API method names the code calls with a literal name."""
    names = set()
    for base in ("agentbot", "bin"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
            for name in files:
                if name.endswith(".py"):
                    with open(os.path.join(dirpath, name), encoding="utf-8") as f:
                        text = f.read()
                    names |= set(re.findall(r"""\.(?:call|_call_retrying)\(\s*["']([a-z][A-Za-z]+)["']""", text))
                    names |= set(re.findall(r"""\bcall\(\s*token,\s*["']([a-z][A-Za-z]+)["']""", text))
                    names |= set(re.findall(r"""/(get[A-Z][A-Za-z]+|set[A-Z][A-Za-z]+)[",]""", text))
    return names


class SpecTests(unittest.TestCase):
    def test_snapshot_is_present_and_recent(self):
        with open(os.path.join(HERE, "bot_api_spec.json"), encoding="utf-8") as f:
            snap = json.load(f)
        self.assertGreater(len(snap["methods"]), 150)
        self.assertRegex(snap["bot_api_version"], r"^\d+\.\d+$")

    def test_every_method_in_the_code_exists_in_the_bot_api(self):
        spec = load_spec()
        used = source_methods()
        self.assertTrue({"sendMessage", "editMessageText", "getUpdates"} <= used, used)
        self.assertEqual(sorted(m for m in used if m not in spec), [])


class FakeIsStrictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tg = FakeTelegram(TOKEN).start()

    @classmethod
    def tearDownClass(cls):
        cls.tg.stop()

    def call(self, method, **params):
        data = urllib.parse.urlencode(params).encode()
        try:
            with urllib.request.urlopen(f"{self.tg.base}/bot{TOKEN}/{method}", data=data) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_unknown_method_and_parameters_are_refused(self):
        self.assertEqual(self.call("sendMesage", chat_id=1, text="x")[0], 404)
        code, body = self.call("sendMessage", chat_id=1, text="x", colour="red")
        self.assertEqual(code, 400)
        self.assertIn("unknown parameter", body["description"])
        self.assertEqual(self.call("sendMessage", chat_id=1)[0], 400)        # text is required
        self.assertTrue(self.tg.violations)

    def test_identical_edit_is_not_modified_like_the_real_api(self):
        _, sent = self.call("sendMessage", chat_id=5, text="hello")
        mid = sent["result"]["message_id"]
        self.assertEqual(self.call("editMessageText", chat_id=5, message_id=mid, text="hi")[0], 200)
        code, body = self.call("editMessageText", chat_id=5, message_id=mid, text="hi")
        self.assertEqual(code, 400)
        self.assertIn("message is not modified", body["description"])

    def test_a_callback_can_be_answered_once(self):
        self.assertEqual(self.call("answerCallbackQuery", callback_query_id="q1")[0], 200)
        self.assertEqual(self.call("answerCallbackQuery", callback_query_id="q1")[0], 400)

    def test_only_buttons_the_bot_sent_can_be_pressed(self):
        markup = json.dumps({"inline_keyboard": [[{"text": "A", "callback_data": "a:1"}]]})
        _, sent = self.call("sendMessage", chat_id=6, text="pick", reply_markup=markup)
        mid = sent["result"]["message_id"]
        self.tg.push_callback(6, "a:1", mid)
        with self.assertRaises(AssertionError):
            self.tg.push_callback(6, "a:2", mid)
        self.tg.push_callback(6, "a:2", mid, strict=False)        # forged on purpose


if __name__ == "__main__":
    unittest.main()
