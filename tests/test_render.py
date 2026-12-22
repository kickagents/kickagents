import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import render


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


class RenderEdgeTests(unittest.TestCase):
    def test_headers_become_bold_and_are_escaped(self):
        self.assertEqual(render.md_to_html("## Results <v2>"), "<b>Results &lt;v2&gt;</b>")
        self.assertEqual(render.md_to_html("#hashtag"), "#hashtag")           # no space: not a header

    def test_code_blocks_without_a_language(self):
        self.assertEqual(render.md_to_html("```a<b```"), "<pre>a&lt;b</pre>")
        self.assertEqual(render.md_to_html("```\nx = 1\n```"), "<pre>x = 1</pre>")
        # a first line with a space or a long word is code, not a language
        self.assertEqual(render.md_to_html("```echo hi\nmore\n```"), "<pre>echo hi\nmore</pre>")
        self.assertNotIn("language-", render.md_to_html("```" + "x" * 20 + "\ny\n```"))

    def test_markup_inside_code_is_not_formatted(self):
        html = render.md_to_html("```\n**not bold** <i>\n```")
        self.assertIn("**not bold** &lt;i&gt;", html)
        self.assertNotIn("<b>", html)

    def test_a_language_cannot_inject_html(self):
        html = render.md_to_html('```"><b>\ncode\n```')
        self.assertNotIn('"><b>', html)
        self.assertTrue(_balanced(html))

    def test_strip_tags_unescapes(self):
        self.assertEqual(render.strip_tags("<b>a &lt;b&gt; &amp; c</b>"), "a <b> & c")

    def test_section_starts(self):
        for line in ("🔴 bug", "# Title", "---", "**[High]** x", "─── part"):
            self.assertTrue(render.is_section_start(line), line)
        for line in ("", "   ", "plain", "**bold**", "#tag"):
            self.assertFalse(render.is_section_start(line), line)

    def test_a_heading_is_not_left_at_the_end_of_a_message(self):
        text = "a" * 40 + "\n" + "b" * 40 + "\n## Next\n" + "c" * 40
        chunks = render.split_md(text, limit=95)
        self.assertTrue(all(not c.rstrip().endswith("## Next") for c in chunks), chunks)
        self.assertTrue(any(c.startswith("## Next") for c in chunks), chunks)

    def test_an_overlong_line_is_cut_hard(self):
        chunks = render.split_md("x" * 250, limit=100)
        self.assertEqual([len(c) for c in chunks], [100, 100, 50])

    def test_a_split_code_block_is_closed_and_reopened_with_its_language(self):
        body = "\n".join(f"print({i})" for i in range(60))
        chunks = render.split_md("```python\n" + body + "\n```", limit=120)
        self.assertGreater(len(chunks), 2)
        for ch in chunks:
            self.assertEqual(ch.count("```") % 2, 0)
            self.assertTrue(ch.startswith("```python"), ch[:20])
        self.assertEqual("\n".join(chunks).count("print("), 60)

    def test_reset_suffix(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        self.assertEqual(render.reset_suffix(""), "")
        self.assertEqual(render.reset_suffix(None), "")
        self.assertEqual(render.reset_suffix("not a date"), "")
        past = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        self.assertRegex(render.reset_suffix(past), r"^ \(resets \w{3} \d\d:\d\d\)$")
        soon = (now + timedelta(minutes=30, seconds=30)).isoformat()
        self.assertRegex(render.reset_suffix(soon), r", in (29|30)m\)$")
        later = (now + timedelta(hours=2, minutes=5, seconds=30)).isoformat()
        self.assertRegex(render.reset_suffix(later), r", in 2h (4|5)m\)$")

    def test_bar_clamps(self):
        self.assertEqual(render.bar(-5), render.bar(0))
        self.assertEqual(render.bar(250), render.bar(100))
        self.assertEqual(render.ktok("12"), "12")
        self.assertEqual(render.ktok("x"), "0")

if __name__ == "__main__":
    unittest.main()
