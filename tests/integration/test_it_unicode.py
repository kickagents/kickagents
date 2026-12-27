"""CORE-E2E-19: an answer of emoji, CJK and an open code block across Telegram's 4096
UTF-16 unit limit, through the real bot process. The fake Bot API counts like Telegram (an
emoji beyond U+FFFF is two units) and refuses a longer text, as the real API does.

Pure rendering checks of the same limit: tests/test_render_limits.py.
"""

from .fake_agent import unicode_answer
from .fake_telegram import utf16_len
from .harness import BotTestCase


class UnicodeAnswer(BotTestCase):
    def test_emoji_cjk_and_an_open_code_block_across_the_limit(self):
        """CORE-E2E-19: every piece <= 4096 UTF-16 units, valid HTML (no plain-text
        fallback), and the pieces add up to the answer."""
        self.activate("claude")
        n0 = len(self.tg.calls)
        self.ask("[[scenario:unicode]] u-unicode", "END-OF-UNICODE", timeout=30)
        sent = [c for c in self.tg.calls[n0:] if c["method"] in ("sendMessage", "editMessageText")
                and str(c["params"].get("chat_id")) == str(self.uid)]
        self.assertEqual([c for c in sent if c["params"].get("parse_mode") != "HTML"
                          and "😀" in str(c["params"].get("text"))], [],
                         "a piece went out as plain text: Telegram refused its HTML")
        for m in self.tg.chat_messages(self.uid):
            self.assertLessEqual(utf16_len(m["text"]), 4096)

        def squash(text):
            return "".join(text.replace("```python", "").replace("```", "").split())
        chat = squash("".join(m["text"] for m in self.tg.chat_messages(self.uid)))
        self.assertIn(squash(unicode_answer()), chat, "the pieces do not add up to the answer")
