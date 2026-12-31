"""Approvals answered from another channel (a phone UI next to the chat): listeners see
every request and its outcome, `decide` answers it, the first answer wins whichever channel
gives it, and the card says where it was answered."""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_approvals import FakeTG

from agentbot import approvals


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTG()
        self.broker = approvals.ApprovalBroker(self.tg, timeout_sec=5, remind_sec=60).start()
        self.addCleanup(self.broker.close)
        self.key = self.broker.register(7, "/tmp", "Claude")
        self.events = []
        self.broker.listeners.append(lambda kind, req: self.events.append((kind, req)))

    def ask_async(self, cmd="git push"):
        out = {}
        t = threading.Thread(target=lambda: out.update(
            r=self.broker.ask(self.key, "Bash", {"command": cmd})))
        t.start()
        self.addCleanup(t.join, 5)
        return t, out

    def wait_request(self, n=1):
        deadline = time.monotonic() + 5
        while len(self.tg.cards) < n and time.monotonic() < deadline:
            time.sleep(0.02)
        reqs = [r for k, r in self.events if k == "request"]
        self.assertEqual(len(reqs), n)
        return reqs[-1]

    def test_listener_sees_the_request_and_decide_allows_it(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.assertEqual((req.tool, req.input, req.run.chat_id), ("Bash", {"command": "git push"}, 7))
        self.assertIs(self.broker.get(req.id), req)
        self.assertEqual(self.broker.decide(req.id, 7, "y", via="Mini App"), "allowed")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        resolved = [r for k, r in self.events if k == "resolved"]
        self.assertEqual(resolved, [req])
        self.assertEqual((req.choice, req.via), ("y", "Mini App"))
        self.assertGreater(req.decided_at, 0)
        self.assertRegex(self.tg.edits[-1][1], r"^✅ Allowed in Mini App, \d\d:\d\d")
        self.assertIsNone(self.tg.edits[-1][2])                    # buttons gone

    def test_first_answer_wins_the_card_tap_after_the_phone_does_nothing(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.assertEqual(self.broker.decide(req.id, 7, "n", via="Mini App"), "denied")
        self.broker.on_callback({"id": "q", "message": {"message_id": 1, "text": "🔐"}}, 7,
                                f"ap:{req.id}:y")
        t.join(3)
        self.assertFalse(out["r"][0])
        self.assertEqual(self.tg.cbq[-1], "This request has already been answered")
        self.assertEqual(len([k for k, _ in self.events if k == "resolved"]), 1)

    def test_the_card_tap_first_then_the_phone_gets_none(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.broker.on_callback({"id": "q", "message": {"message_id": 1}}, 7, f"ap:{req.id}:y")
        t.join(3)
        self.assertEqual(out["r"], (True, ""))
        self.assertEqual(req.via, "")
        self.assertTrue(self.tg.edits[-1][1].startswith("✅ Allowed\n"))   # wording unchanged
        self.assertIsNone(self.broker.decide(req.id, 7, "n", via="Mini App"))

    def test_concurrent_answers_settle_once(self):
        t, out = self.ask_async()
        req = self.wait_request()
        results = []
        go = threading.Event()

        def answer(choice):
            go.wait()
            results.append(self.broker.decide(req.id, 7, choice, via="Mini App"))
        threads = [threading.Thread(target=answer, args=("y" if i % 2 else "n",)) for i in range(8)]
        for th in threads:
            th.start()
        go.set()
        for th in threads:
            th.join(3)
        t.join(3)
        self.assertEqual(len([r for r in results if r]), 1)
        self.assertEqual(len([k for k, _ in self.events if k == "resolved"]), 1)

    def test_another_chat_cannot_decide(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.assertIsNone(self.broker.decide(req.id, 8, "y", via="Mini App"))
        self.assertIsNone(self.broker.decide("nope", 7, "y", via="Mini App"))
        self.broker.decide(req.id, 7, "n")
        t.join(3)

    def test_always_from_another_channel_stores_the_rule(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.assertEqual(self.broker.decide(req.id, 7, "a", via="Mini App"), "always")
        t.join(3)
        self.assertIn("and from now on: Bash: git push", self.tg.edits[-1][1])
        self.assertEqual(self.broker.ask(self.key, "Bash", {"command": "git push"}), (True, ""))

    def test_an_always_that_loses_the_race_stores_no_rule(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.broker.on_callback({"id": "q", "message": {"message_id": 1}}, 7, f"ap:{req.id}:n")
        t.join(3)
        self.assertFalse(out["r"][0])
        # the phone's "Always" arrives a moment later: too late, and it must not allow later
        done = self.broker._resolve(req, True, "", "late", "a", "Mini App", remember=True)
        self.assertFalse(done)
        self.assertEqual(self.broker.rules, {})
        self.assertIsNone(self.broker.decide(req.id, 7, "a", via="Mini App"))
        self.assertEqual(self.broker.rules, {})

    def test_unknown_choices_deny(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.assertEqual(self.broker.decide(req.id, 7, "maybe", via="Mini App"), "denied")
        t.join(3)
        self.assertFalse(out["r"][0])

    def test_the_task_ending_is_reported_as_resolved(self):
        t, out = self.ask_async()
        req = self.wait_request()
        self.broker.unregister(self.key)
        t.join(3)
        self.assertFalse(out["r"][0])
        self.assertEqual([k for k, _ in self.events], ["request", "resolved"])
        self.assertEqual(req.choice, "")

    def test_extra_rows_go_under_the_card_and_a_failing_one_is_skipped(self):
        self.broker.extra_rows = lambda req: [[{"text": "Open", "url": f"https://x/?r={req.id}"}]]
        t, out = self.ask_async()
        req = self.wait_request()
        rows = self.tg.cards[-1][2]["inline_keyboard"]
        self.assertEqual(rows[-1], [{"text": "Open", "url": f"https://x/?r={req.id}"}])
        self.broker.decide(req.id, 7, "n")
        t.join(3)

        def broken(req):
            raise RuntimeError("bug")
        self.broker.extra_rows = broken
        with self.assertLogs("agentbot.approvals", "WARNING"):
            t, out = self.ask_async()
            req = self.wait_request(2)
        self.assertEqual(len(self.tg.cards[-1][2]["inline_keyboard"]), 2)   # the usual buttons
        self.broker.decide(req.id, 7, "n")
        t.join(3)

    def test_answered_while_the_card_was_being_sent_the_card_is_updated_after(self):
        sent = threading.Event()
        release = threading.Event()
        real = self.tg.send_card

        def slow(chat_id, text, markup=None, html=False, silent=True):
            sent.set()
            release.wait(3)
            return real(chat_id, text, markup)
        self.tg.send_card = slow
        t, out = self.ask_async()
        self.assertTrue(sent.wait(3))
        req = [r for k, r in self.events if k == "request"][0]
        self.assertEqual(self.broker.decide(req.id, 7, "y", via="Mini App"), "allowed")
        release.set()
        t.join(3)
        self.assertTrue(self.tg.edits and self.tg.edits[-1][1].startswith("✅ Allowed in Mini App"))

    def test_a_failing_listener_does_not_block_the_decision(self):
        def broken(kind, req):
            raise RuntimeError("bug")
        self.broker.listeners.insert(0, broken)
        with self.assertLogs("agentbot.approvals", "WARNING"):
            t, out = self.ask_async()
            req = self.wait_request()
            self.broker.decide(req.id, 7, "y")
            t.join(3)
        self.assertEqual(out["r"], (True, ""))


if __name__ == "__main__":
    unittest.main()
