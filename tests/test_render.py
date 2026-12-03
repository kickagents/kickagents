import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import render  # noqa: E402


def _balanced(html):
    return all(len(re.findall("<" + t + "[ >]", html)) == len(re.findall("</" + t + ">", html))
               for t in ("b", "code", "pre", "blockquote"))


class RenderTests(unittest.TestCase):
    def test_escape_and_bold_code(self):
        html = render.md_to_html("**bold** and `x<y` and <script>")
        self.assertIn("<b>bold</b>", html)
        self.assertIn("<code>x&lt;y</code>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertTrue(_balanced(html))

    def test_code_block_language_and_escape(self):
        html = render.md_to_html("```java\nif (a<b && c>d) {}\n```")
        self.assertIn('<pre><code class="language-java">', html)
        self.assertIn("a&lt;b &amp;&amp; c&gt;d", html)
        self.assertTrue(_balanced(html))

    def test_blockquote(self):
        html = render.md_to_html("> quoted line\nnormal")
        self.assertIn("<blockquote>quoted line</blockquote>", html)
        self.assertTrue(_balanced(html))

    def test_split_keeps_code_fence_intact(self):
        text = ("intro line\n\n```py\n" + "\n".join(f"line{i}" for i in range(200)) + "\n```\n\ntail")
        chunks = render.split_md(text, limit=300)
        # every chunk must have balanced ``` fences -> valid HTML per chunk
        for ch in chunks:
            self.assertEqual(ch.count("```") % 2, 0, f"unbalanced fence in chunk:\n{ch[:80]}")
            self.assertTrue(_balanced(render.md_to_html(ch)))

    def test_split_breaks_on_sections(self):
        text = "\n".join(f"🔴 finding {i}\nbody text for {i}" for i in range(6))
        chunks = render.split_md(text, limit=60)
        for ch in chunks:
            self.assertTrue(ch.lstrip().startswith("🔴"), f"chunk not at a section: {ch[:30]}")

    def test_split_never_empty(self):
        self.assertEqual(render.split_md("", 100), [""])

    def test_strip_ansi_unwraps_osc8_links(self):
        raw = "visit: \x1b]8;;https://claude.com/cai/oauth/authorize?code=true\x07link\x1b]8;;\x07"
        out = render.strip_ansi(raw)
        self.assertIn("https://claude.com/cai/oauth/authorize?code=true", out)
        self.assertNotIn("\x1b", out)
        self.assertEqual(render.strip_ansi("plain"), "plain")

    def test_bar_and_ktok(self):
        self.assertEqual(render.bar(0).count("█"), 0)
        self.assertEqual(render.bar(100).count("░"), 0)
        self.assertTrue(render.bar(50).startswith("[") and render.bar(50).endswith("]"))
        self.assertEqual(render.ktok(13760), "13.8k")
        self.assertEqual(render.ktok(47), "47")
        self.assertEqual(render.ktok(None), "0")


if __name__ == "__main__":
    unittest.main()
