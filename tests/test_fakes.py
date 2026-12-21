"""The test doubles implement the real transport interface (agentbot.telegram.Transport),
so the core calls one interface and never probes for methods or keywords."""

from __future__ import annotations

import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import telegram

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from fakes import FakeTransport
from test_app import FakeTG

METHODS = [n for n, v in vars(telegram.Transport).items()
           if callable(v) and not n.startswith("_")]


def params(fn):
    return [p.name for p in inspect.signature(fn).parameters.values() if p.name != "self"]


class TransportContractTests(unittest.TestCase):
    def test_the_protocol_lists_what_the_core_calls(self):
        for name in ("send", "send_card", "send_markup", "send_document", "edit_message",
                     "delete_message", "answer_cbq", "send_keyboard", "backing_off"):
            self.assertIn(name, METHODS)

    def test_telegram_and_the_fakes_match_the_protocol(self):
        for cls in (telegram.Telegram, FakeTransport, FakeTG):
            for name in METHODS:
                with self.subTest(cls=cls.__name__, method=name):
                    want = params(getattr(telegram.Transport, name))
                    self.assertEqual(params(getattr(cls, name)), want)
        self.assertEqual(FakeTransport().text_transforms, [])

    def test_send_quiet_never_resends_after_an_error_inside_send(self):
        calls = []

        class Broken(FakeTransport):
            def send(self, chat_id, text, silent=False, into=None):
                calls.append(silent)
                raise TypeError("a bug in a text transform")

        with self.assertRaises(TypeError):
            telegram.send_quiet(Broken(), 1, "status")
        self.assertEqual(calls, [True])                    # one attempt, not a resend

    def test_send_quiet_still_serves_an_older_transport_without_silent(self):
        got = []

        class Old:
            def send(self, chat_id, text):
                got.append(text)

        telegram.send_quiet(Old(), 1, "status")
        self.assertEqual(got, ["status"])


if __name__ == "__main__":
    unittest.main()
