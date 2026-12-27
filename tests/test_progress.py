"""Progress card (agentbot/progress.py): steps formatted like the old message stream,
edited in place while live, closed into plain step messages."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import progress, render

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/ helpers
from fakes import FakeTransport

BASH = "🔧 Bash\n```sh\npython3 - <<'PY'\nprint(1 < 2)\nPY\n```"


class FakeTG(FakeTransport):
    def __init__(self):
        super().__init__()
        self.sent, self.edits, self.deleted, self.plain = [], [], [], []

    def send_card(self, chat_id, text, markup=None, html=False, silent=True):
        self.sent.append((text, markup))
        return 100 + len(self.sent)

    def edit_message(self, chat_id, message_id, text, markup=None, html=False):
        self.edits.append((message_id, text, markup))
        return True

    def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)
        return True

    def send(self, chat_id, text, silent=False, into=None):
        self.plain.append(text)
        return False


class FormatTests(unittest.TestCase):
    def test_steps_look_exactly_like_the_old_stream(self):
        lines = [BASH, "🔧 webFetch · https://x.si/a", "⛔ not allowed: webFetchToolCall"]
        old = render.md_to_html("\n".join(lines))              # what the old stream sent
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Cursor · demo", "r:stop:1", min_interval=1)
        for line in lines:
            card.add(line)
        card.update(force=True)
        live = tg.sent[-1][0]
        self.assertIn('<pre><code class="language-sh">python3 - &lt;&lt;', live)
        self.assertTrue(live.endswith(old))                    # header on top, then the same
        self.assertTrue(live.startswith("⏳ <b>Cursor · demo</b>"))
        card.finish("done")
        self.assertEqual(tg.edits[-1][1], old)                 # closed: the old message
        self.assertIsNone(tg.edits[-1][2])

    def test_agent_text_is_told_apart_from_steps(self):
        self.assertTrue(progress.is_agent_text("Let me look at the tests."))
        # an answer with a code snippet is still the answer, not a step (it was sent twice:
        # inside the card and as the answer)
        self.assertTrue(progress.is_agent_text(
            "Fixed it:\n\n```python\ndef add(a, b):\n    return a + b\n```"))
        for line in (BASH, "📄 Read · a.py", "  ↳ exit 1", "", "💭 thinking…"):
            self.assertFalse(progress.is_agent_text(line), line)

    def test_elapsed_format(self):
        self.assertEqual(progress.fmt_elapsed(5), "5s")
        self.assertEqual(progress.fmt_elapsed(75), "1m 15s")
        self.assertEqual(progress.fmt_elapsed(3700), "1h 01m")


class CardTests(unittest.TestCase):
    def test_sent_once_then_edited_with_a_stop_button(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:3", min_interval=1)
        card.add("📄 Read · a.py")
        card.update()
        self.assertEqual(len(tg.sent), 1)
        self.assertEqual(tg.sent[0][1]["inline_keyboard"][0][0]["callback_data"], "r:stop:3")
        card.add(BASH)
        card.update(force=True)
        self.assertEqual(len(tg.edits), 1)
        self.assertIn("<pre>", tg.edits[-1][1])

    def test_every_new_live_card_is_reported_once(self):
        tg, seen = FakeTG(), []
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:3", min_interval=1)
        card.on_live = seen.append
        card.add("📄 Read · a.py")
        card.update()
        card.add("📄 Read · b.py")
        card.update(force=True)                  # an edit: same card
        card.split()                             # the agent speaks: the next card is new
        card.add("📄 Read · c.py")
        card.resume()
        self.assertEqual(seen, [101, 102])

    def test_a_broken_live_callback_never_stops_the_card(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude", "r:stop:3", min_interval=1)
        card.on_live = lambda mid: 1 / 0
        card.update(force=True)
        self.assertEqual(card.message_id, 101)

    def test_edits_are_throttled_and_identical_text_is_not_resent(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Codex · web", "r:stop:1", min_interval=60)
        card.add("🔧 one")
        card.update()
        card.add("🔧 two")
        card.update()                                   # within the interval: skipped
        self.assertEqual(tg.edits, [])
        card.update(force=True)
        card.update(force=True)                         # same text: no second edit
        self.assertEqual(len(tg.edits), 1)

    def test_a_run_with_no_steps_keeps_the_card_for_the_answer(self):
        tg = FakeTG()
        progress.ProgressCard(tg, 1, "Cursor · x", "r:stop:1").finish("done")
        self.assertEqual(tg.sent, [])
        card = progress.ProgressCard(tg, 1, "Cursor · x", "r:stop:1")
        card.update(force=True)                      # "starting…" was shown
        shown = card.message_id
        card.finish("done")
        self.assertEqual(tg.deleted, [])             # what the user saw never vanishes
        self.assertEqual(card.take_spare(), shown)   # the answer is written into it
        self.assertIsNone(card.take_spare())

    def test_an_unused_empty_card_ends_as_a_plain_header(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Cursor · x", "r:stop:1")
        card.update(force=True)
        shown = card.message_id
        card.finish("done")
        card.close_spare("✅")
        self.assertEqual(tg.deleted, [])
        self.assertEqual(tg.edits[-1][0], shown)
        self.assertTrue(tg.edits[-1][1].startswith("✅ <b>Cursor · x</b>"))
        self.assertIsNone(tg.edits[-1][2])           # no Stop button left

    def test_a_stop_says_so_above_the_steps(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:1")
        card.add("📄 Read · a.py")
        card.update(force=True)
        card.finish("stopped")
        self.assertTrue(tg.edits[-1][1].startswith("🛑 <b>Stopped</b> after"))
        self.assertIn("📄 Read · a.py", tg.edits[-1][1])

    def test_a_full_card_is_closed_and_a_new_one_opens(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:1", min_interval=1)
        for i in range(60):
            card.add(f"🔧 Bash\n```sh\necho step {i} {'x' * 60}\n```")
            card.update(force=True)
        self.assertGreater(len(tg.sent), 1)
        for text, _markup in tg.sent:
            self.assertLessEqual(len(text), progress.MAX_CARD_CHARS + 200)
        closed = [e for e in tg.edits if e[2] is None]
        self.assertTrue(closed and not closed[0][1].startswith("⏳"))   # plain old message
        self.assertIn("echo step 0 ", closed[0][1])                    # nothing lost

    def test_one_huge_script_is_split_like_the_old_stream(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:1")
        card.add("🔧 Bash\n```sh\n" + "\n".join(f"echo line {i}" for i in range(900)) + "\n```")
        card.update(force=True)
        self.assertTrue(tg.plain)                         # earlier parts as messages
        self.assertLessEqual(len(tg.sent[-1][0]), progress.MAX_CARD_CHARS + 200)


class SplitTests(unittest.TestCase):
    def test_the_agent_speaking_closes_the_card_and_the_next_step_opens_a_new_one(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Claude · api", "r:stop:1", min_interval=1)
        card.add("📄 Read · a.py")
        card.update(force=True)
        first = card.message_id
        card.split()
        self.assertEqual(tg.edits[-1], (first, "📄 Read · a.py", None))   # the old message
        card.update(force=True)                              # words not out yet: no card
        self.assertEqual(len(tg.sent), 1)
        card.resume()                                        # words out: time and Stop again
        self.assertEqual(len(tg.sent), 2)
        self.assertIn("working…", tg.sent[-1][0])

    def test_an_empty_card_becomes_the_agent_text_when_it_speaks_first(self):
        tg = FakeTG()
        card = progress.ProgressCard(tg, 1, "Cursor · x", "r:stop:1")
        card.update(force=True)
        shown = card.message_id
        card.split()
        self.assertEqual(tg.deleted, [])
        self.assertEqual(card.take_spare(), shown)


class FlakyLineTests(unittest.TestCase):
    """CORE-E2E-22 and CORE-E2E-27 at unit level."""

    def test_closing_edit_waits_for_retry_after(self):
        import time
        from unittest import mock
        tg = FakeTG()
        tg.retry_until = time.monotonic() + 4.0
        card = progress.ProgressCard(tg, 1, "Claude · demo", "r:stop:1", min_interval=1)
        card.add("🔧 Read a.py")
        card.message_id = 101
        slept = []
        with mock.patch.object(progress.time, "sleep", slept.append):
            card.finish("done")
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 3.5)
        self.assertLessEqual(slept[0], 4.0)
        self.assertEqual(tg.edits[-1][0], 101)

    def test_live_updates_skip_their_turn_while_backing_off(self):
        tg = FakeTG()
        tg.backing_off = lambda: True
        card = progress.ProgressCard(tg, 1, "Claude · demo", "r:stop:1", min_interval=1)
        card.update(force=True)                    # the first send is not an edit
        card.add("🔧 Read a.py")
        card.update(force=True)
        self.assertEqual(tg.edits, [])

    def test_failed_closing_edits_and_orphans_are_retried_at_the_end(self):
        class Flaky(FakeTG):
            down = True

            def edit_message(self, chat_id, message_id, text, markup=None, html=False):
                super().edit_message(chat_id, message_id, text, markup, html)
                return not self.down
        tg = Flaky()
        card = progress.ProgressCard(tg, 1, "Claude · demo", "r:stop:1", min_interval=1)
        card.add("🔧 Read a.py")
        card.update(force=True)                    # card 101 with Stop
        card.split()                               # closing edit fails: the line is down
        card.orphan(77)                            # a spare the words could not go into
        tg.down = False
        card.close_spare("✅")
        closed = [(mid, markup) for mid, _, markup in tg.edits[-2:]]
        self.assertEqual(closed, [(101, None), (77, None)])
        self.assertEqual(card.unclosed, [])

    def test_still_offline_at_the_end_retries_later_with_backoff(self):
        class Down(FakeTG):
            fails = 2

            def edit_message(self, chat_id, message_id, text, markup=None, html=False):
                super().edit_message(chat_id, message_id, text, markup, html)
                if self.fails:
                    self.fails -= 1
                    return False
                return True
        tg = Down()
        card = progress.ProgressCard(tg, 1, "Claude · demo", "r:stop:1", min_interval=1)
        delays = []
        due = []                                   # what the timer thread would run
        card._schedule = lambda delay, fn: (delays.append(delay), due.append(fn))
        card.orphan(77)
        card.close_spare("✅")                     # fails now and at +5 s, works at +15 s
        while due:
            due.pop(0)()
        self.assertEqual(delays, list(progress.CLOSE_RETRY_DELAYS[:2]))
        self.assertEqual([e[0] for e in tg.edits], [77, 77, 77])
        self.assertEqual(card.unclosed, [])

    def test_later_retries_give_up_after_the_last_delay(self):
        class Never(FakeTG):
            def edit_message(self, chat_id, message_id, text, markup=None, html=False):
                super().edit_message(chat_id, message_id, text, markup, html)
                return False
        tg = Never()
        card = progress.ProgressCard(tg, 1, "Claude · demo", "r:stop:1", min_interval=1)
        delays = []
        due = []
        card._schedule = lambda delay, fn: (delays.append(delay), due.append(fn))
        card.orphan(77)
        card.close_spare("✅")
        while due:
            due.pop(0)()
        self.assertEqual(delays, list(progress.CLOSE_RETRY_DELAYS))
        self.assertEqual(len(tg.edits), 1 + len(progress.CLOSE_RETRY_DELAYS))

if __name__ == "__main__":
    unittest.main()
