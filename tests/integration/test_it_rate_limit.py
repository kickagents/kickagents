"""CORE-E2E-22: Telegram answers 429 with retry_after on editMessageText while the progress
card streams. No edit goes out before the time is up (live updates skip their turn, the
closing edit waits), the card loses its Stop button and the answer arrives.
"""

from .harness import BotTestCase


class EditRateLimit(BotTestCase):
    def test_no_edit_before_retry_after_and_the_answer_arrives(self):
        """CORE-E2E-22: retry_after=6 on the first card edit of a 6 s stream; the run
        ends inside the wait, so the closing edit has to wait too."""
        self.activate("claude")
        self.tg.fail_next["editMessageText"] = [{"code": 429, "retry_after": 6, "chat_id": self.uid}]
        n0 = len(self.tg.calls)
        self.ask("[[scenario:drip]] steps=24 u-drip", "drip done", timeout=40)
        edits = [c for c in self.tg.calls[n0:] if c["method"] == "editMessageText"
                 and str(c["params"].get("chat_id")) == str(self.uid)]
        self.assertGreaterEqual(len(edits), 2, edits)
        t429 = edits[0]["t"]
        early = [round(c["t"] - t429, 2) for c in edits[1:] if c["t"] - t429 < 6 - 0.05]
        self.assertEqual(early, [], "edits sent before retry_after was over (seconds after the 429)")
        self.assertFalse(self.tg.find_button(self.uid, "r:stop:"), "the card kept its Stop button")
