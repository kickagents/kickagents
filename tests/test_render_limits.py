"""Rendering against Telegram's real limits (CORE-E2E-19, CORE-E2E-20).

- CORE-E2E-19: Telegram counts message length in UTF-16 code units (an emoji beyond U+FFFF
  counts twice) and refuses more than 4096. Long answers with emoji, CJK and code blocks
  that cross the limit are split so every piece fits, every piece is valid HTML on its own
  and the pieces put together are the original text.
- CORE-E2E-20: a seeded property test. Random text full of HTML and Markdown special
  characters goes through the real transport (`Telegram.send`) into the strict fake Bot
  API: no message may be refused (no 400, so no plain-text fallback) and no character may
  be lost.

Deterministic: `random.Random(seed)`, no network beyond 127.0.0.1.
"""

import os
import random
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from agentbot import render  # noqa: E402
from agentbot.telegram import Telegram  # noqa: E402

from integration.fake_telegram import FakeTelegram, parse_html, utf16_len  # noqa: E402

# what markdown -> Telegram HTML removes or replaces on purpose (markers, bullets) and the
# whitespace a split may move; everything else must reach the user unchanged
_MARKUP = set("#>*`•-+")


def visible(text):
    return "".join(ch for ch in text if not ch.isspace() and ch not in _MARKUP)


def rendered_chunks(text):
    """What send() does: split, then markdown -> HTML per chunk."""
    return [render.md_to_html(chunk) for chunk in render.split_md(text)]


EMOJI = ["😀", "🚀", "🎉", "👍🏽", "🇩🇪", "👨‍👩‍👧", "🧪", "€", "→"]
CJK = ["汉", "字", "テ", "キ", "ス", "ト", "한", "국", "어"]


def unicode_text(rng):
    """A long answer of prose, emoji, CJK and fenced code, sized to cross 4096 units."""
    parts = []
    while utf16_len("".join(parts)) < 12000:
        kind = rng.random()
        if kind < 0.35:
            parts.append("".join(rng.choice(EMOJI) for _ in range(rng.randint(1, 2600))) + "\n")
        elif kind < 0.6:
            parts.append("".join(rng.choice(CJK) for _ in range(rng.randint(1, 3000))) + "\n")
        elif kind < 0.8:
            body = "".join(f"x{i} = '{rng.choice(EMOJI)}{rng.choice(CJK)}'\n"
                           for i in range(rng.randint(1, 600)))
            parts.append("```python\n" + body + "```\n")
        else:
            parts.append("Plain words with <tags> & ampersands. " * rng.randint(1, 40) + "\n\n")
    return "".join(parts)


class Utf16Split(unittest.TestCase):
    """CORE-E2E-19 (unit level; the bot-level case is in tests/integration/test_it_limits.py)."""

    def check(self, text):
        chunks = rendered_chunks(text)
        seen = []
        for html in chunks:
            plain = parse_html(html)
            self.assertIsNotNone(plain, f"unbalanced HTML: {html[:200]!r}")
            self.assertLessEqual(utf16_len(plain), 4096, "a piece over Telegram's limit")
            seen.append(plain)
        want = visible(text.replace("```python", "").replace("```", ""))
        self.assertEqual(visible("".join(seen)), want, "the pieces do not add up to the text")
        return chunks

    def test_one_line_of_emoji_longer_than_the_limit(self):
        chunks = self.check("🎉" * 3000)              # 3000 characters, 6000 units
        self.assertGreaterEqual(len(chunks), 2)

    def test_open_code_block_on_the_boundary(self):
        text = "😀" * 1700 + "\n```python\n" + "".join(f"s{i} = '🚀漢字'\n" for i in range(600)) + "```"
        chunks = self.check(text)
        self.assertTrue(all(c.count("<pre") == c.count("</pre>") for c in chunks))
        self.assertGreaterEqual(sum("<pre" in c for c in chunks), 2, "the block was not reopened")

    def test_surrogate_pairs_are_never_cut(self):
        # 3499 single units, then an emoji that would straddle the 3500-unit cut
        chunks = render.split_md("a" * 3499 + "😀" * 10)
        for chunk in chunks:
            chunk.encode("utf-16-le", "strict")         # a lone surrogate would raise
        self.assertEqual("".join(chunks), "a" * 3499 + "😀" * 10)

    def test_random_unicode_answers(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                self.check(unicode_text(random.Random(seed)))


# -- CORE-E2E-20 --
ALPHABET = list("abc xyz 012 <>&\"'*_`[]()#-+~|\\/=!.,:;") + ["\n", "\n", "\n\n", "&amp;",
                                                            "&lt;", "<b>", "</i>", "**",
                                                            "> ", "# ", "- ", "😀", "汉"]


def fuzz_text(rng):
    pieces = []
    for _ in range(rng.randint(1, 120)):
        r = rng.random()
        if r < 0.05:
            pieces.append("\n```\n")                   # a fence of its own (no language)
        elif r < 0.1:
            pieces.append("`" + "".join(rng.choice("ab<>&*_") for _ in range(rng.randint(1, 6))) + "`")
        elif r < 0.15:
            pieces.append("**" + "".join(rng.choice("ab<>&`") for _ in range(rng.randint(1, 6))) + "**")
        else:
            pieces.append(rng.choice(ALPHABET))
    text = "".join(pieces)
    # the only fences are the ones added above: no accidental ``` from single backticks
    out = []
    for i, part in enumerate(text.split("\n```\n")):
        while "```" in part:
            part = part.replace("```", "``")
        out.append(part)
    text = "\n```\n".join(out)
    return text if text.strip() else "x"


def fence_free(text):
    return text.replace("```", "")


class EntityFuzz(unittest.TestCase):
    """CORE-E2E-20: 500 random texts through Telegram.send into the strict fake."""

    @classmethod
    def setUpClass(cls):
        cls.fake = FakeTelegram("777:FUZZ").start()
        cfg = types.SimpleNamespace(api=f"{cls.fake.base}/bot777:FUZZ/", api_base=cls.fake.base,
                                    bot_token="777:FUZZ", redact_secrets=False)
        cls.tg = Telegram(cfg)

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def test_500_random_texts_are_never_refused_and_keep_every_character(self):
        rng = random.Random(20261227)
        refused = []
        for i in range(500):
            text = fuzz_text(rng)
            chat = 50000 + i
            n0 = len(self.fake.calls)
            self.tg.send(chat, text)
            calls = [c for c in self.fake.calls[n0:] if c["method"] == "sendMessage"]
            if any(c["params"].get("parse_mode") != "HTML" for c in calls):
                refused.append(text)                    # HTML refused: plain-text fallback
                continue
            got = visible("".join(m["text"] for m in self.fake.chat_messages(chat)))
            self.assertEqual(got, visible(fence_free(text)), f"text changed: {text!r}")
        self.assertEqual(refused[:5], [], f"{len(refused)} of 500 texts were refused as HTML")
        self.assertEqual(self.fake.violations, [])

    def test_known_tricky_inputs(self):
        for chat, text in enumerate([
                "**a`b**c`", "`a**b`c**", "**x** and `y**` **z**", "<b>not a tag</b> & co",
                "# heading with `code` and **bold**", "> quote **bold\n> still** quote",
                "- item `<br>`\n* item **&**", "a **b `c` d** e", "``` not a fence", "**`**`"], 60000):
            with self.subTest(text=text):
                n0 = len(self.fake.calls)
                self.tg.send(chat, text)
                calls = [c for c in self.fake.calls[n0:] if c["method"] == "sendMessage"]
                self.assertTrue(calls)
                self.assertTrue(all(c["params"].get("parse_mode") == "HTML" for c in calls),
                                f"refused as HTML: {text!r}")


if __name__ == "__main__":
    unittest.main()
