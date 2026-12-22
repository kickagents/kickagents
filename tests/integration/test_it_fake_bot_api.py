"""The fake Bot API itself: JSON request bodies (other Bot API clients, such as a store bot
written in another language, send JSON instead of a form) are understood and checked
against the same Bot API snapshot."""

import json
import unittest
import urllib.error
import urllib.request

from .fake_telegram import FakeTelegram


class FakeBotApiJsonTests(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTelegram("9:JSON").start()
        self.addCleanup(self.tg.stop)

    def post(self, method, payload):
        req = urllib.request.Request(f"{self.tg.base}/bot9:JSON/{method}",
                                     data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_json_message_with_markup_is_recorded_and_its_button_can_be_pressed(self):
        markup = {"inline_keyboard": [[{"text": "Team", "callback_data": "team"}]]}
        status, body = self.post("sendMessage", {"chat_id": 42, "text": "<b>hi</b>",
                                                 "parse_mode": "HTML", "reply_markup": markup,
                                                 "disable_notification": True})
        self.assertEqual(status, 200)
        mid = body["result"]["message_id"]
        self.assertEqual(self.tg.chat_text(42), "hi")
        self.assertEqual(self.tg.find_button(42, "team"), (mid, "team"))
        self.tg.push_callback(42, "team", mid)          # strict: the button exists
        self.assertEqual(self.tg.violations, [])

    def test_json_call_with_an_unknown_parameter_is_a_contract_violation(self):
        status, body = self.post("sendMessage", {"chat_id": 42, "text": "x", "colour": "red"})
        self.assertEqual(status, 400)
        self.assertIn("unknown parameter", body["description"])
        self.assertEqual(len(self.tg.violations), 1)

    def test_raw_updates_reach_getupdates(self):
        self.tg.push_update({"pre_checkout_query": {"id": "pc1", "currency": "XTR"}})
        status, body = self.post("getUpdates", {"offset": 0, "timeout": 0})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"][0]["pre_checkout_query"]["id"], "pc1")


if __name__ == "__main__":
    unittest.main()
